import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from meiva_meta_harness.domain.to_user.delivery.sqlite_store import (
    append_inline_publication,
    append_publication_reference,
    has_publication_reference,
    latest_publication_id,
    publications_after,
)
from meiva_meta_harness.domain.to_user.delivery.timeline_row import (
    latest_publication_seq,
    publication_timeline_seq,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AT = datetime(2026, 12, 18, tzinfo=UTC)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    _ = conn.executescript(AGENT_DB.ddl)
    return conn


@pytest.mark.parametrize("mode", ["naive", "prefix"])
def test_automatic_reply_references_are_the_written_publications(mode: str) -> None:
    conn = _conn()
    stored = append_publication_reference(conn, "reply:1", b"k" * 32, mode=mode, created_at=_AT)  # pyright: ignore[reportArgumentType]
    assert (stored.id, stored.mode, stored.content) == (1, mode, None)


def test_the_removed_sdk_mode_is_refused_on_write_and_schema() -> None:
    conn = _conn()
    with pytest.raises(ValueError):
        _ = append_publication_reference(conn, "reply:1", b"k" * 32, mode="sdk", created_at=_AT)  # pyright: ignore[reportArgumentType]
    with pytest.raises(sqlite3.IntegrityError):
        _ = conn.execute(
            "INSERT INTO agent_publications (source_key, mode, content, created_at) "
            "VALUES ('raw', 'sdk', 'x', '2026-12-18T00:00:00+00:00')"
        )
    assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (0,)


def test_a_record_reference_follows_the_existing_publications_and_replays() -> None:
    conn = _conn()
    _ = conn.executemany(
        "INSERT INTO agent_publications (id, source_key, mode, content, suggestions, created_at) "
        "VALUES (?, ?, 'naive', ?, '[\"Continue\"]', ?)",
        [(i, f"display:{i}", f"Original public reply {i}", _AT.isoformat()) for i in range(1, 473)],
    )
    assert latest_publication_id(conn) == 472
    assert has_publication_reference(conn, "display:472")
    assert has_publication_reference(conn, "472")
    assert not has_publication_reference(conn, "0472")

    source = b"r" * 32
    new_final = append_publication_reference(
        conn, "record-final", source, mode="prefix", created_at=_AT + timedelta(seconds=1)
    )
    replay = append_publication_reference(
        conn, "record-final", source, mode="prefix", created_at=_AT + timedelta(seconds=2)
    )
    assert replay == replace(new_final, replayed=True)
    assert latest_publication_id(conn) == new_final.id == 473
    assert has_publication_reference(conn, "record-final")
    assert conn.execute(
        "SELECT content, suggestions FROM agent_publications WHERE id = 472"
    ).fetchone() == ("Original public reply 472", '["Continue"]')


def test_each_publication_allocates_one_stored_sequence_and_replay_reuses_it() -> None:
    conn = _conn()
    reply = append_publication_reference(
        conn,
        "reply:1",
        b"k" * 32,
        mode="prefix",
        created_at=_AT,  # pyright: ignore[reportArgumentType]
    )
    inline = append_inline_publication(
        conn, "display:1", "Visible update", created_at=_AT, suggestions=("Continue",)
    )
    replay = append_publication_reference(
        conn,
        "reply:1",
        b"k" * 32,
        mode="prefix",
        created_at=_AT,  # pyright: ignore[reportArgumentType]
    )
    assert publication_timeline_seq(conn, reply.id) == 1
    assert publication_timeline_seq(conn, inline.id) == 2
    assert publication_timeline_seq(conn, replay.id) == 1
    assert latest_publication_seq(conn) == 2
    assert conn.execute("SELECT count(*) FROM agent_timeline_row").fetchone() == (2,)


def test_publications_after_reads_ledger_rows_with_their_timeline_sequence() -> None:
    conn = _conn()
    inline = append_inline_publication(conn, "display:1", "Visible update", created_at=_AT)
    reply = append_publication_reference(conn, "reply:1", b"k" * 32, mode="prefix", created_at=_AT)

    events = publications_after(conn, after_id=0, limit=10)

    assert [event.publication for event in events] == [inline, reply]
    assert [event.timeline_seq for event in events] == [1, 2]
    assert [
        event.publication.id for event in publications_after(conn, after_id=inline.id, limit=10)
    ] == [reply.id]
    assert [event.publication.id for event in publications_after(conn, after_id=0, limit=1)] == [
        inline.id
    ]


@pytest.mark.parametrize(
    "created_at",
    ["not-a-date", "2026-12-18T00:00:00"],
)
def test_publications_after_rejects_a_malformed_publication_timestamp(created_at: str) -> None:
    conn = _conn()
    _ = conn.execute(
        "INSERT INTO agent_publications (id, source_key, mode, content, created_at) "
        "VALUES (1, 'raw', 'naive', 'malformed', ?)",
        (created_at,),
    )
    _ = conn.execute(
        "INSERT INTO agent_timeline_row (kind, publication_id) VALUES ('publication', 1)"
    )
    with pytest.raises(ValueError):
        _ = publications_after(conn, after_id=0, limit=10)


def test_publications_after_rejects_a_publication_without_its_timeline_row() -> None:
    conn = _conn()
    _ = conn.execute(
        "INSERT INTO agent_publications (id, source_key, mode, content, created_at) "
        "VALUES (1, 'raw', 'naive', 'orphan', ?)",
        (_AT.isoformat(),),
    )
    with pytest.raises(ValueError):
        _ = publications_after(conn, after_id=0, limit=10)
