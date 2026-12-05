# meiva:note
# The `harness_timeline_read` operation on a real record: the session record names the session and its working
# directory, the file lives where the session's own Claude home puts it, and the inbox rows claimed around the
# time the rows were written say who sent what. A session with no record, or no file yet, has an empty timeline.
# meiva:link docs/decisions/agents/graph/2026-11-13-timeline-read-from-the-record.md
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.sent import (
    BATCH_ROWS,
    MAX_ROWS,
    load_sent_rows,
    sent_inputs,
)
from base.api_contracts.runtime_event import RuntimeBodyState
from base.db import create_agent
from base.lm.harness.antigravity.tests.support import request_content
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import (
    MAX_SCAN_BYTES,
    inputs_path,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.window import input_wire_ids as agy_input_wire_ids
from base.lm.harness.antigravity.transcript.window import wire_id as agy_wire_id
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.entries import InputRow
from base.lm.harness.session.transcript.record_file import (
    RecordFile,
    UnreadRows,
    extend_jsonl_anchor,
)
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.paths import harness_sessions_dir, workspace_dir
from ops.harness_timeline import read_harness_body_batch, read_harness_timeline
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


def _request(agent: int, **fields: object) -> HarnessTimelineReadRequest:
    base: dict[str, object] = {
        "agent_id": agent,
        "harness": "claude_code",
        "limit": 50,
        "before": None,
        "explicit_visibility": False,
        "delivery_mode": "naive",
    }
    return HarnessTimelineReadRequest.model_validate({**base, **fields})


def _session(tmp_path: Path, agent: int, *, write_file: bool) -> Path:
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


def test_quote_matches_a_confirmed_claude_input_with_an_unfamiliar_origin(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    inbound_id = _claimed(db_conn, agent, "Persisted inbound", "k1")
    home = _session(tmp_path, agent, write_file=True)
    [path] = (tmp_path / ".claude/projects").glob("*/*.jsonl")
    row = {
        "type": "user",
        "uuid": key_uuid("k1"),
        "timestamp": "2026-11-12T08:57:00.000Z",
        "isSidechain": False,
        "promptId": "p-1",
        "origin": {"kind": "something-new"},
        "message": {"role": "user", "content": "Persisted inbound"},
    }
    _ = path.write_text(
        json.dumps(row) + "\n" + json.dumps({**row, "origin": {"kind": "human"}}) + "\n"
    )
    environ = {"HOME": str(tmp_path)}
    unread = UnreadRows()
    [item] = read_harness_timeline(
        _request(agent), pool=pool, home=home, unread=unread, environ=environ
    ).items
    assert item.inbound_id == inbound_id and item.item_id == "h0.0"
    assert item.source_message_id is not None
    receipt = read_harness_timeline(
        _request(agent, quote_identity=item.source_message_id, quote_inbound_id=inbound_id),
        pool=pool,
        home=home,
        unread=unread,
        environ=environ,
    )
    assert receipt.quote_applied and receipt.quote_evidence is not None
    assert receipt.quote_evidence.inbound_id == inbound_id


def _claimed(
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


def test_a_real_record_is_projected_with_the_inbox_rows_that_sent_its_input(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    first = _claimed(db_conn, agent, "Think briefly, then use Bash", "k1")
    second = _claimed(db_conn, agent, "and tell me the output", "k1")
    home = _session(tmp_path, agent, write_file=True)

    window = read_harness_timeline(
        _request(agent), pool=pool, home=home, unread=UnreadRows(), environ={"HOME": str(tmp_path)}
    )

    kinds = [item.kind for item in window.items]
    assert kinds == [
        "inbound_chat",
        "inbound_chat",
        "agent_reasoning",
        "agent_code",
        "code_output",
        "agent_reasoning",
        "agent_chat",
    ]
    assert [item.inbound_id for item in window.items[:2]] == [first, second]
    assert window.size == len(FIXTURE.read_bytes()) and not window.has_more
    keys = {item.item_id: item.publication_key for item in window.items}
    [reply] = [item for item in window.items if item.kind == "agent_chat"]
    assert re.fullmatch(r"harness:claude:[0-9a-f-]+", keys[reply.item_id] or "")
    assert [key for item_id, key in keys.items() if item_id != reply.item_id] == [None] * 6


def test_a_session_with_no_record_or_no_file_yet_has_an_empty_timeline(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    environ = {"HOME": str(tmp_path)}
    none = read_harness_timeline(
        _request(agent), pool=pool, home=tmp_path / "home", unread=UnreadRows(), environ=environ
    )
    assert (none.items, none.has_more, none.size) == ([], False, 0)
    assert none.unreadable == "no_session"
    home = _session(tmp_path, agent, write_file=False)
    unwritten = read_harness_timeline(
        _request(agent), pool=pool, home=home, unread=UnreadRows(), environ=environ
    )
    assert (unwritten.items, unwritten.has_more, unwritten.size) == ([], False, 0)
    assert unwritten.unreadable == "file_missing"


def test_a_page_before_an_item_ends_at_that_row(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    home = _session(tmp_path, agent, write_file=True)
    environ = {"HOME": str(tmp_path)}
    head = read_harness_timeline(
        _request(agent, limit=2), pool=pool, home=home, unread=UnreadRows(), environ=environ
    )
    oldest = int(head.items[0].item_id.removeprefix("h").split(".")[0])
    page = read_harness_timeline(
        _request(agent, limit=2, before=oldest),
        pool=pool,
        home=home,
        unread=UnreadRows(),
        environ=environ,
    )
    assert head.has_more
    assert all(int(i.item_id.removeprefix("h").split(".")[0]) < oldest for i in page.items)


def test_a_window_stops_at_the_floor_and_the_session_must_be_the_one_asked_for(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    home = _session(tmp_path, agent, write_file=True)
    environ = {"HOME": str(tmp_path)}
    whole = read_harness_timeline(
        _request(agent, limit=1000), pool=pool, home=home, unread=UnreadRows(), environ=environ
    )
    floor = int(whole.items[2].item_id.removeprefix("h").split(".")[0])
    kept = read_harness_timeline(
        _request(agent, limit=1000, floor=floor, session_id=SESSION),
        pool=pool,
        home=home,
        unread=UnreadRows(),
        environ=environ,
    )
    assert [item.item_id for item in kept.items] == [
        item.item_id for item in whole.items if int(item.item_id[1:].split(".")[0]) >= floor
    ]
    assert kept.has_more is False
    other = read_harness_timeline(
        _request(agent, session_id="another-session"),
        pool=pool,
        home=home,
        unread=UnreadRows(),
        environ=environ,
    )
    assert (other.items, other.unreadable) == ([], "session_mismatch")


def test_a_native_harness_is_refused_by_the_external_record_reader(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    with pytest.raises(ValueError, match="not read from its record"):
        _ = read_harness_timeline(
            _request(agent, harness="meiva"),
            pool=pool,
            home=tmp_path,
            unread=UnreadRows(),
            environ={},
        )


def test_a_message_queued_for_days_before_it_was_claimed_is_still_matched(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    queued = _claimed(db_conn, agent, "sent days ago", "k1", created="2026-11-07T08:56:50Z")
    home = _session(tmp_path, agent, write_file=True)
    window = read_harness_timeline(
        _request(agent), pool=pool, home=home, unread=UnreadRows(), environ={"HOME": str(tmp_path)}
    )
    assert window.items[0].inbound_id == queued, "the wait does not matter, only the id"


def _rows(conn: psycopg.Connection, agent: int, count: int, claimed: str) -> None:
    conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, created_at, claimed_at, payload) "
        "SELECT %s, 'x', 'chat', 'user', 'done', TIMESTAMPTZ '2026-10-01' + g * interval '1 minute', %s, "
        "jsonb_build_object('harness_input_key', 'filler-' || g) FROM generate_series(1, %s) AS g",
        (agent, claimed, count),
    )
    conn.commit()


def test_an_input_no_inbox_row_names_costs_one_batch_and_one_that_cannot_be_found_stops_at_the_cap(
    db_conn: psycopg.Connection,
) -> None:
    agent = create_agent(db_conn)
    _rows(db_conn, agent, 2500, "2026-11-20T00:00:00Z")
    at = datetime(2026, 11, 12, tzinfo=UTC)
    own = load_sent_rows(
        db_conn,
        agent,
        until=at,
        wanted={"unknown": InputRow(at + timedelta(days=30))},
        wire_id=key_uuid,
    )
    assert (own.rows, own.scanned) == ([], BATCH_ROWS)
    newest = at + timedelta(days=19)
    capped = load_sent_rows(
        db_conn, agent, until=newest, wanted={"unknown": InputRow(at)}, wire_id=key_uuid
    )
    assert capped.scanned == MAX_ROWS


def test_a_row_far_back_among_many_is_found_by_its_id(db_conn: psycopg.Connection) -> None:
    agent = create_agent(db_conn)
    _rows(db_conn, agent, 2500, "2026-12-01T00:00:00Z")
    newest = datetime(2026, 12, 1, tzinfo=UTC)  # time-bomb-ok: rows of a fixed-date fixture
    wire = key_uuid("filler-1900")
    found = load_sent_rows(
        db_conn, agent, until=newest, wanted={wire: InputRow(newest)}, wire_id=key_uuid
    )
    assert [row.input_keys for row in found.rows] == [("filler-1900",)]
    assert found.scanned <= MAX_ROWS


def test_the_hosts_own_input_with_fewer_rows_than_a_batch_raises_no_warning(
    db_conn: psycopg.Connection, loguru_records: LogRecords
) -> None:
    agent = create_agent(db_conn)
    _ = _claimed(db_conn, agent, "only row", "k1")
    at = datetime(2026, 11, 12, tzinfo=UTC)
    found = load_sent_rows(
        db_conn, agent, until=at, wanted={"host-own": InputRow(at)}, wire_id=key_uuid
    )
    assert found.rows == [] and loguru_records.events("harness_timeline_inputs_unmatched") == []


# meiva:note
# A row a halted turn handed back was handed over again under a new key (task #7423), and the record holds
# both handovers: the row is found under each key and shown with each, so neither input goes unmatched.
def test_a_handed_back_row_is_found_under_every_key_it_was_handed_over_under(
    db_conn: psycopg.Connection, loguru_records: LogRecords
) -> None:
    agent = create_agent(db_conn)
    row = _claimed(db_conn, agent, "check the release", "inbound-1-handback-1")
    db_conn.execute(
        "UPDATE inbound_messages SET payload = payload || jsonb_build_object("
        "'harness_quota_retries', 1, 'harness_handed_keys', jsonb_build_array('inbound-40')) WHERE id = %s",
        (row,),
    )
    db_conn.commit()
    at = datetime(2026, 11, 12, 8, 57, tzinfo=UTC)
    wanted = {key_uuid("inbound-40"): InputRow(at), key_uuid("inbound-1-handback-1"): InputRow(at)}

    found = load_sent_rows(db_conn, agent, until=at, wanted=wanted, wire_id=key_uuid)

    assert [r.input_keys for r in found.rows] == [("inbound-40", "inbound-1-handback-1")]
    grouped = sent_inputs(found.rows)
    assert {key: [item.inbound_id for item in items] for key, items in grouped.items()} == {
        "inbound-40": [row],
        "inbound-1-handback-1": [row],
    }
    assert loguru_records.events("harness_timeline_inputs_unmatched") == []


# meiva:note
# An input older than the oldest row the scan reached is outside the range the cap allows and is not a fault; one inside
# the range that no row names is reported.
def test_an_input_beyond_the_scanned_range_is_not_reported_and_one_within_it_is(
    db_conn: psycopg.Connection, loguru_records: LogRecords
) -> None:
    agent = create_agent(db_conn)
    _rows(db_conn, agent, 2500, "2026-11-20T00:00:00Z")
    newest = datetime(2026, 11, 20, tzinfo=UTC)  # time-bomb-ok: rows of a fixed-date fixture
    old = newest - timedelta(days=60)
    beyond = load_sent_rows(
        db_conn,
        agent,
        until=newest,
        wanted={key_uuid("old"): InputRow(old)},
        wire_id=key_uuid,
    )
    assert beyond.scanned == MAX_ROWS
    assert loguru_records.events("harness_timeline_inputs_unmatched") == []
    within = load_sent_rows(
        db_conn,
        agent,
        until=newest,
        wanted={key_uuid("new"): InputRow(newest)},
        wire_id=key_uuid,
    )
    assert within.scanned == MAX_ROWS
    assert len(loguru_records.events("harness_timeline_inputs_unmatched")) == 1


def _agy_record(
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


def _sent(key: str, text: str, at: str) -> dict[str, object]:
    return {
        "type": "USER_INPUT",
        "created_at": at,
        "content": request_content(text),
        "_sent_key": key,
        "_sent_text": text,
    }


def _planner(text: str, at: str) -> dict[str, object]:
    return {"type": "PLANNER_RESPONSE", "created_at": at, "content": text}


def _inbound(window: HarnessTimelineWindow) -> list[tuple[int | None, str]]:
    return [(i.inbound_id, i.payload) for i in window.items if i.kind == "inbound_chat"]


def _read_agy(
    pool: ConnectionPool, agent: int, home: Path, tmp_path: Path, **fields: object
) -> HarnessTimelineWindow:
    return read_harness_timeline(
        _request(agent, harness="antigravity", **fields),
        pool=pool,
        home=home,
        unread=UnreadRows(),
        environ={"HOME": str(tmp_path)},
    )


def test_agy_ledger_matching_preserves_uploads_notes_and_page_identity(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    other = create_agent(db_conn)
    first = _claimed(db_conn, agent, "hello attachments", "batch")
    _ = _claimed(db_conn, other, "hello attachments", "batch")
    note = _claimed(db_conn, agent, "memory instruction", "batch")
    hidden = _claimed(db_conn, agent, "restart note", "batch")
    upload = {
        "name": "paper.txt",
        "size": 12,
        "content_type": "text/plain",
        "batch_id": "a" * 32,
        "ordinal": 0,
    }
    db_conn.execute(
        "UPDATE inbound_messages SET payload=%s::jsonb WHERE id=%s",
        (
            json.dumps(
                {
                    "harness_input_key": "batch",
                    "image_uploads": [{"batch_id": "b" * 32, "ordinal": 1}],
                    "upload_files": [upload, {"batch_id": "bad"}],
                }
            ),
            first,
        ),
    )
    db_conn.execute(
        "UPDATE inbound_messages SET kind='system_note', payload=%s::jsonb WHERE id=%s",
        (json.dumps({"harness_input_key": "batch", "note_tag": "memory"}), note),
    )
    db_conn.execute(
        "UPDATE inbound_messages SET kind='system_note', payload=%s::jsonb WHERE id=%s",
        (json.dumps({"harness_input_key": "batch", "note_tag": "lifecycle_restart"}), hidden),
    )
    db_conn.commit()
    at = "2026-11-12T08:57:00Z"
    text = "hello attachments memory instruction restart note"
    rows = [
        _sent("batch", text, at),
        _planner("first reply", at),
        _sent("batch", text, at),
        _planner("second reply", at),
    ]
    home = _agy_record(tmp_path, agent, rows, stamp=at)

    def read(before: int | None = None, limit: int = 50):
        return _read_agy(pool, agent, home, tmp_path, before=before, limit=limit)

    full = read()
    inbound = [item for item in full.items if item.kind == "inbound_chat"]
    assert len(inbound) == 1
    assert inbound[0].inbound_id == first
    assert inbound[0].images == [f"/api/agents/{agent}/uploads/{'b' * 32}/1"]
    assert inbound[0].files is not None
    assert len(inbound[0].files) == 1
    assert inbound[0].files[0].url == f"/api/agents/{agent}/uploads/{'a' * 32}/0"
    notes = [item for item in full.items if item.kind == "system_marker"]
    assert [(item.source, item.payload) for item in notes] == [("memory", "memory instruction")]
    assert _paged_items(read) == full.items


def test_a_new_agy_input_takes_its_own_row_and_never_an_earlier_one_whose_text_it_holds(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    one = _claimed(
        db_conn, agent, "1", "k-one", "2026-11-26T07:00:16.300Z", "2026-11-26T07:00:16.365Z"
    )
    two = _claimed(
        db_conn, agent, "B", "k-two", "2026-11-26T07:06:52.596Z", "2026-11-26T07:06:52.896Z"
    )
    rows = [
        _sent("k-one", "1", "2026-11-26T07:00:16Z"),
        _planner("ok", "2026-11-26T07:00:20Z"),
        _sent("k-two", "B", "2026-11-26T07:06:52Z"),
    ]
    home = _agy_record(tmp_path, agent, rows)
    assert _inbound(_read_agy(pool, agent, home, tmp_path)) == [(one, "1"), (two, "B")]

    record = tmp_path / ".gemini/antigravity-cli/brain" / SESSION / ".system_generated/logs"
    file = AntigravityRecordFile(record / "transcript_full.jsonl")
    wanted = agy_input_wire_ids(file.rows_before(file.complete_end(), 1).rows)
    assert len(wanted) == 1
    found = load_sent_rows(
        db_conn,
        agent,
        until=max(held.stamp for held in wanted.values()),
        wanted=wanted,
        wire_id=agy_wire_id,
    )
    assert [row.id for row in found.rows] == [two]


def test_a_batch_of_agy_rows_sharing_one_key_is_matched_through_the_ledger(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    first = _claimed(
        db_conn, agent, "first", "batch", "2026-11-26T07:00:00Z", "2026-11-26T07:00:05Z"
    )
    second = _claimed(
        db_conn, agent, "second", "batch", "2026-11-26T07:00:01Z", "2026-11-26T07:00:05Z"
    )
    rows = [_sent("batch", "first\n\nsecond", "2026-11-26T07:00:06Z")]
    home = _agy_record(tmp_path, agent, rows)
    assert _inbound(_read_agy(pool, agent, home, tmp_path)) == [
        (first, "first"),
        (second, "second"),
    ]


def test_an_agy_row_the_ledger_does_not_name_shows_no_user_bubble(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    mine = _claimed(db_conn, agent, "B", "k-mine", "2026-11-26T07:06:52Z", "2026-11-26T07:06:53Z")
    rows: list[dict[str, object]] = [
        {
            "type": "USER_INPUT",
            "created_at": "2026-11-26T07:06:50Z",
            "content": "<USER_REQUEST>B</USER_REQUEST>",
        },
        _sent("synthetic-control-key", "context reset", "2026-11-26T07:06:00Z"),
        _sent("k-mine", "B", "2026-11-26T07:06:54Z"),
    ]
    home = _agy_record(tmp_path, agent, rows)
    assert _inbound(_read_agy(pool, agent, home, tmp_path)) == [(mine, "B")]


def _paged_items(read: Callable[[int | None, int], HarnessTimelineWindow]) -> list[TimelineItem]:
    actual = []
    before = None
    for _ in range(10):
        page = read(before, 1)
        actual = page.items + actual
        if not page.has_more:
            break
        before = int(page.items[0].item_id[1:].split(".")[0])
    else:
        pytest.fail("page cursor did not finish")
    return actual


@pytest.mark.parametrize(
    "mismatch",
    [
        None,
        "agent_id",
        "epoch",
        "placement_revision",
        "sealed_end",
        "position",
        "anchor",
        "rewrite",
        "missing",
    ],
)
def test_record_body_batch_reads_the_same_anchor_or_keeps_its_identity(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool, mismatch: str | None
) -> None:
    agent = create_agent(db_conn)
    home = _session(tmp_path, agent, write_file=True)
    [path] = (tmp_path / ".claude/projects").glob("*/*.jsonl")
    environ = {"HOME": str(tmp_path)}
    unread = UnreadRows()
    old = read_harness_timeline(
        _request(agent), pool=pool, home=home, unread=unread, environ=environ
    )
    item = next(item for item in old.items if item.kind == "agent_chat")
    offset, block = (int(part) for part in item.item_id[1:].split("."))
    file = RecordFile(path)
    end = file.complete_end()
    row = file.row_at(offset)
    assert row is not None
    binding, seal_anchor = _seal_record(db_conn, agent, "claude_code", path, end)
    seq = "9007199254740993"
    key = source_key(agent, SESSION, item.item_id, "reply")
    locator = {
        "seq": seq,
        "source_key": key,
        "start": offset + int(mismatch == "position"),
        "end": row.end,
        "block": block,
        "anchor": "0" * 64 if mismatch == "anchor" else anchor_digest(row.row),
    }
    batch = {
        "wire_version": 1,
        "agent_id": agent + int(mismatch == "agent_id"),
        "epoch": int(mismatch == "epoch"),
        "harness": "claude_code",
        "session_id": SESSION,
        "binding_id": binding,
        "binding_revision": 0,
        "placement_revision": 1 + int(mismatch == "placement_revision"),
        "record_revision": "r1",
        "floor": 0,
        "sealed_end": end + int(mismatch == "sealed_end"),
        "seal_anchor": seal_anchor,
        "locators": [locator],
    }
    _change_bound_record(path, mismatch, offset=offset, row_end=row.end)
    request = _request(agent + int(mismatch == "agent_id"), body_batch=batch)
    result = read_harness_body_batch(
        request, pool=pool, home=home, environ=environ, machine="runner", unread=unread
    )
    [hydrated] = result.bodies
    assert (hydrated.seq, hydrated.source_key) == (seq, key)
    if mismatch is None:
        assert hydrated.body_state is RuntimeBodyState.AVAILABLE
        assert hydrated.item is not None and hydrated.item.publication_key is not None
        assert (hydrated.item.item_id, hydrated.item.payload) == (item.item_id, item.payload)
        assert hydrated.item.publication_key == item.publication_key
    else:
        assert hydrated.body_state is RuntimeBodyState.REVISION_PENDING
        assert hydrated.item is None


def _change_bound_record(path: Path, mismatch: str | None, *, offset: int, row_end: int) -> None:
    if mismatch == "rewrite":
        data = path.read_bytes()
        original = data[offset:row_end]
        _ = path.write_bytes(
            data[:offset] + original.replace(b'"assistant"', b'"user_____"', 1) + data[row_end:]
        )
    if mismatch == "missing":
        path.unlink()


def _seal_record(
    db_conn: psycopg.Connection, agent: int, harness: str, path: Path, end: int
) -> tuple[UUID, str]:
    start_anchor = sha256(b"").hexdigest()
    seal_anchor = extend_jsonl_anchor(start_anchor, path.read_bytes()[:end])
    binding = uuid4()
    _ = db_conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,%s,%s,'birth')",
        (agent, harness, SESSION),
    )
    _ = db_conn.execute(
        "INSERT INTO runtime_record_bindings "
        "(binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,process_generation,state) "
        "VALUES (%s,%s,0,%s,%s,'runner',1,1,'active')",
        (binding, agent, SESSION, harness),
    )
    _ = db_conn.execute(
        "INSERT INTO runtime_source_watermarks "
        "(binding_id,source_kind,source_identity,locator,record_revision,epoch_start,legacy_settled_cut,"
        "handoff_end,start_anchor_digest,handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id) "
        "VALUES (%s,'record',%s,%s,'r1',0,0,0,%s,%s,%s,1,%s,%s)",
        (binding, SESSION, str(path), start_anchor, start_anchor, end, seal_anchor, uuid4()),
    )
    db_conn.commit()
    return binding, seal_anchor


def test_agy_body_batch_preserves_input_identity_and_healthy_reply_when_ledger_cannot_be_read(
    tmp_path: Path, db_conn: psycopg.Connection, pool: ConnectionPool
) -> None:
    agent = create_agent(db_conn)
    at = "2026-11-12T08:57:00Z"
    inbound = _claimed(db_conn, agent, "hello", "input")
    home = _agy_record(tmp_path, agent, [_sent("input", "hello", at), _planner("world", at)])
    [path] = (tmp_path / ".gemini").glob("**/transcript_full.jsonl")
    end = path.stat().st_size
    binding, seal_anchor = _seal_record(db_conn, agent, "antigravity", path, end)
    sealed = RecordFile(path).sealed_rows(0, end)
    assert sealed is not None
    locators = [
        {
            "seq": str(index),
            "source_key": source_key(agent, SESSION, f"h{row.offset}.0", kind),
            "start": row.offset,
            "end": row.end,
            "block": 0,
            "anchor": anchor_digest(row.row),
        }
        for index, (row, kind) in enumerate(zip(sealed.rows, ("input", "reply"), strict=True), 1)
    ]
    request = _request(
        agent,
        harness="antigravity",
        body_batch={
            "wire_version": 1,
            "agent_id": agent,
            "epoch": 0,
            "harness": "antigravity",
            "session_id": SESSION,
            "binding_id": binding,
            "binding_revision": 0,
            "placement_revision": 1,
            "record_revision": "r1",
            "floor": 0,
            "sealed_end": end,
            "seal_anchor": seal_anchor,
            "locators": locators,
        },
    )

    def read():
        return read_harness_body_batch(
            request,
            pool=pool,
            home=home,
            environ={"HOME": str(tmp_path)},
            machine="runner",
            unread=UnreadRows(),
        ).bodies

    original, reply = read()
    assert original.item is not None and original.item.inbound_id == inbound
    assert reply.item is not None and reply.item.payload == "world"

    ledger = inputs_path(path)
    saved = ledger.read_bytes()
    for invalid in (b"invalid JSON\n", b"{}\n", b"\xff\n", b"\n" * MAX_SCAN_BYTES):
        _ = ledger.write_bytes(saved + invalid)
        pending, healthy = read()
        assert pending.body_state is RuntimeBodyState.REVISION_PENDING
        assert pending.item is None
        assert (pending.seq, pending.source_key) == (original.seq, original.source_key)
        assert healthy == reply
    _ = ledger.write_bytes(saved)
    assert read() == (original, reply)
