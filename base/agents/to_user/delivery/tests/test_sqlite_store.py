import sqlite3
from datetime import UTC, datetime

import pytest

from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    append_publication_reference,
    ensure_publication_schema,
    import_publications,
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
