import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    append_publication_reference,
    ensure_publication_schema,
    has_publication_reference,
    import_publications,
    latest_publication_id,
)

_AT = datetime(2026, 12, 18, tzinfo=UTC)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    ensure_publication_schema(conn)
    return conn


@pytest.mark.parametrize("mode", ["naive", "prefix"])
def test_automatic_reply_references_are_the_written_publications(mode: str) -> None:
    conn = _conn()
    stored = append_publication_reference(conn, "reply:1", b"k" * 32, mode=mode, created_at=_AT)  # pyright: ignore[reportArgumentType]
    assert (stored.id, stored.mode, stored.content) == (1, mode, None)


def test_the_removed_sdk_mode_is_refused_on_write_import_and_schema() -> None:
    conn = _conn()
    with pytest.raises(ValueError):
        _ = append_publication_reference(conn, "reply:1", b"k" * 32, mode="sdk", created_at=_AT)  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError):
        _ = import_publications(conn, [StoredPublication(5, "legacy", "sdk", _AT, content="x")])  # pyright: ignore[reportArgumentType]
    with pytest.raises(sqlite3.IntegrityError):
        _ = conn.execute(
            "INSERT INTO agent_publications (source_key, mode, content, created_at) "
            "VALUES ('raw', 'sdk', 'x', '2026-12-18T00:00:00+00:00')"
        )
    assert conn.execute("SELECT count(*) FROM agent_publications").fetchone() == (0,)


def test_imported_inline_history_and_new_record_reference_keep_their_identities() -> None:
    conn = _conn()
    published = [
        StoredPublication(
            index,
            f"display:{index}",
            "naive",
            _AT,
            content=f"Original public reply {index}",
            suggestions=("Continue",),
        )
        for index in range(1, 473)
    ]
    assert import_publications(conn, published) == published
    assert all(row.replayed for row in import_publications(conn, published))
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
