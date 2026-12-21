import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from meiva_meta_harness.domain.to_user.delivery.sqlite_store import (
    PublicationKeyConflictError,
    append_inline_publication,
    has_publication_reference,
    latest_publication_id,
    latest_publication_seq,
    publication_by_id,
    publication_by_key,
)
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AT = datetime(2026, 12, 18, 0, 0, tzinfo=UTC)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(AGENT_DB.ddl)
    conn.execute("BEGIN")
    return conn


def test_inline_publication_writes_assistant_message_and_replays() -> None:
    conn = _conn()
    first = append_inline_publication(
        conn, "display:1", "Hello user", created_at=_AT, suggestions=("Continue",)
    )
    replay = append_inline_publication(
        conn,
        "display:1",
        "Hello user",
        created_at=_AT + timedelta(seconds=5),
        suggestions=("Continue",),
    )
    assert replay == replace(first, replayed=True)
    assert latest_publication_id(conn) == first.id == 1
    assert latest_publication_seq(conn) == 1
    assert has_publication_reference(conn, "display:1")
    assert has_publication_reference(conn, "pub:display:1")
    assert has_publication_reference(conn, "1")
    assert not has_publication_reference(conn, "01")
    assert publication_by_key(conn, "display:1") == first
    loaded = publication_by_id(conn, first.id)
    assert loaded is not None and loaded.content == "Hello user"


def test_conflicting_publication_key_raises() -> None:
    conn = _conn()
    first = append_inline_publication(conn, "display:1", "First body", created_at=_AT)
    with pytest.raises(PublicationKeyConflictError) as exc:
        _ = append_inline_publication(conn, "display:1", "Different body", created_at=_AT)
    assert exc.value.publication_id == first.id


def test_schema_drops_legacy_publication_and_timeline_row_tables() -> None:
    conn = _conn()
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    assert "timeline_items" in tables
    assert "timeline_meta" in tables
    assert "agent_publications" not in tables
    assert "agent_timeline_row" not in tables
