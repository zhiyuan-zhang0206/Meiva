import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from base.agents.to_user.delivery.sqlite_store import (
    MAX_PUBLICATION_ID,
    PublicationIdExhaustedError,
    PublicationKeyConflictError,
    PublicationMode,
    StoredPublication,
    append_publication_content,
    append_publication_reference,
    ensure_publication_schema,
    has_present_publication_after,
    import_publications,
    latest_publication_id,
    read_present_publications,
    read_publications,
)
from base.db.sqlite.write import MIN_SQLITE_VERSION, write_transaction
from base.host.boundary.untyped import object_of

pytestmark = pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires the platform SQLite writer"
)

NOW = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
NAIVE = NOW.replace(tzinfo=None)
NON_STRINGS = cast("tuple[str, ...]", (1,))
REF_A = b"a" * 32
REF_B = b"b" * 32


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with write_transaction(tmp_path / "agent.db", darwin=False, timeout_s=1) as connection:
        ensure_publication_schema(connection)
        yield connection


def _append(
    conn: sqlite3.Connection, key: str, ref: bytes, mode: str = "naive"
) -> StoredPublication:
    return append_publication_reference(
        conn, key, ref, mode=cast("PublicationMode", mode), created_at=NOW
    )


def test_empty_log_has_latest_zero(conn: sqlite3.Connection) -> None:
    assert latest_publication_id(conn) == 0


def test_ids_are_monotone_and_latest_is_max(conn: sqlite3.Connection) -> None:
    first = _append(conn, "turn-1", REF_A)
    second = _append(conn, "turn-2", REF_B, "prefix")
    assert (first.id, second.id) == (1, 2)
    assert latest_publication_id(conn) == 2
    assert [p.id for p in read_publications(conn, after_id=1, limit=10)] == [2]


def test_replay_returns_same_publication_without_new_id(conn: sqlite3.Connection) -> None:
    first = _append(conn, "turn-1", REF_A)
    again = _append(conn, "turn-1", REF_A)
    assert (again.id, again.replayed, first.replayed) == (first.id, True, False)
    assert latest_publication_id(conn) == first.id


@pytest.mark.parametrize(("ref", "mode"), [(REF_B, "naive"), (REF_A, "prefix")])
def test_same_key_with_different_reference_conflicts(
    conn: sqlite3.Connection, ref: bytes, mode: str
) -> None:
    first = _append(conn, "turn-1", REF_A)
    with pytest.raises(PublicationKeyConflictError) as raised:
        _ = _append(conn, "turn-1", ref, mode)
    assert raised.value.publication_id == first.id
    assert latest_publication_id(conn) == first.id


@pytest.mark.parametrize(
    ("key", "ref", "mode"),
    [("", REF_A, "naive"), ("k", b"short", "naive"), ("k", REF_A, "sdk")],
)
def test_non_canonical_reference_is_rejected(
    conn: sqlite3.Connection, key: str, ref: bytes, mode: str
) -> None:
    with pytest.raises(ValueError, match=r"canonical|business key"):
        _ = _append(conn, key, ref, mode)
    assert latest_publication_id(conn) == 0


def test_rollback_leaves_no_id_gap_or_row(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_publication_schema(conn)
        _ = _append(conn, "turn-1", REF_A)
    with (
        pytest.raises(RuntimeError, match="boom"),
        write_transaction(database, darwin=False, timeout_s=1) as conn,
    ):
        _ = _append(conn, "turn-2", REF_B)
        raise RuntimeError("boom")
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert latest_publication_id(conn) == 1
        assert _append(conn, "turn-2", REF_B).id == 2


def test_inline_sdk_content_shares_the_one_id_ledger(conn: sqlite3.Connection) -> None:
    ref = _append(conn, "turn-1", REF_A)
    inline = append_publication_content(
        conn, "sdk-1", "hello", mode="sdk", suggestions=("a", "b"), created_at=NOW
    )
    assert (ref.id, inline.id) == (1, 2)
    assert latest_publication_id(conn) == 2
    again = append_publication_content(
        conn, "sdk-1", "hello", mode="sdk", suggestions=("a", "b"), created_at=NOW
    )
    assert (again.id, again.replayed) == (2, True)
    stored = read_publications(conn, limit=10)
    assert [(p.runtime_source_key, p.content, p.suggestions) for p in stored] == [
        (REF_A, None, ()),
        (None, "hello", ("a", "b")),
    ]


def test_inline_key_reuse_with_other_content_conflicts(conn: sqlite3.Connection) -> None:
    first = append_publication_content(conn, "sdk-1", "hello", mode="sdk", created_at=NOW)
    with pytest.raises(PublicationKeyConflictError) as raised:
        _ = append_publication_content(conn, "sdk-1", "other", mode="sdk", created_at=NOW)
    assert raised.value.publication_id == first.id
    with pytest.raises(PublicationKeyConflictError):
        _ = _append(conn, "sdk-1", REF_A)
    with pytest.raises(ValueError, match="non-empty"):
        _ = append_publication_content(conn, "sdk-2", "", mode="sdk", created_at=NOW)


def test_reference_row_cannot_carry_content(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _ = conn.execute(
            "INSERT INTO agent_publications (source_key, runtime_source_key, mode, content, "
            "created_at) VALUES ('k', ?, 'naive', 'x', '2026-12-12T00:00:00+00:00')",
            (REF_A,),
        )


def _legacy(
    pid: int, key: str, content: str | None = None, suggestions: tuple[str, ...] = ()
) -> StoredPublication:
    return StoredPublication(pid, key, "sdk", NOW, content=content, suggestions=suggestions)


def test_import_keeps_legacy_ids_and_next_id_follows_the_max(conn: sqlite3.Connection) -> None:
    rows = [
        StoredPublication(7, "auto", "naive", NOW, runtime_source_key=REF_A),
        _legacy(12, "inline", "hi", ("x",)),
        _legacy(30, "gone"),
    ]
    assert [p.id for p in import_publications(conn, rows)] == [7, 12, 30]
    assert latest_publication_id(conn) == 30
    assert [p.replayed for p in import_publications(conn, rows)] == [True] * 3
    assert _append(conn, "fresh", REF_B).id == 31
    assert [p.id for p in read_publications(conn, limit=10)] == [7, 12, 30, 31]


def test_import_conflicts_on_id_or_key_reuse(conn: sqlite3.Connection) -> None:
    _ = import_publications(conn, [_legacy(5, "k", content="a")])
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [_legacy(5, "k", content="b")])
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [_legacy(6, "k", content="a")])
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [_legacy(5, "other", content="a")])
    assert latest_publication_id(conn) == 5


def test_rejected_import_leaves_no_row_and_no_sequence_side_effect(
    conn: sqlite3.Connection,
) -> None:
    _ = import_publications(conn, [_legacy(7, "k", content="a")])
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [_legacy(2**62, "k", content="a")])
    assert latest_publication_id(conn) == 7
    assert _append(conn, "fresh", REF_B).id == 8


@pytest.mark.parametrize(
    "bad",
    [
        StoredPublication(9, "k", "sdk", NAIVE, content="x"),
        StoredPublication(9, "k", "sdk", NOW, suggestions=("s",)),
        StoredPublication(9, "k", "sdk", NOW, content="   "),
        StoredPublication(9, "k", "sdk", NOW, content="x", suggestions=NON_STRINGS),
        StoredPublication(9, "k", "sdk", NOW, content="x", suggestions=("a", "a")),
        StoredPublication(9, "k", "sdk", NOW, runtime_source_key=REF_A),
        StoredPublication(9, "k", "naive", NOW, content="x", runtime_source_key=REF_A),
    ],
)
def test_invalid_rows_are_rejected_before_any_write(
    conn: sqlite3.Connection, bad: StoredPublication
) -> None:
    with pytest.raises(ValueError):
        _ = import_publications(conn, [bad])
    assert read_publications(conn, limit=10) == []
    assert _append(conn, "fresh", REF_B).id == 1


def test_invalid_append_leaves_no_row(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        _ = append_publication_content(
            conn,
            "k",
            "x",
            mode="sdk",
            suggestions=NON_STRINGS,
            created_at=NOW,
        )
    with pytest.raises(ValueError):
        _ = append_publication_content(conn, "k", "x", mode="sdk", created_at=NAIVE)
    assert latest_publication_id(conn) == 0


def _sequence(conn: sqlite3.Connection) -> object:
    cursor = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'agent_publications'")
    return object_of(cursor.fetchone)


def test_captured_conflict_in_a_committed_transaction_moves_nothing(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        ensure_publication_schema(conn)
        _ = import_publications(conn, [_legacy(7, "k", "a")])
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        for bad_id in (8, 2**62, 2**63 - 1, 2**63):
            with pytest.raises((PublicationKeyConflictError, ValueError)):
                _ = import_publications(conn, [_legacy(bad_id, "k", "a")])
    with write_transaction(database, darwin=False, timeout_s=1) as conn:
        assert _sequence(conn) == (7,)
        assert [p.id for p in read_publications(conn, limit=10)] == [7]
        assert _append(conn, "fresh", REF_B).id == 8


def test_a_conflicting_batch_leaves_no_half_batch(conn: sqlite3.Connection) -> None:
    _ = import_publications(conn, [_legacy(5, "k", "a")])
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [_legacy(6, "new", "b"), _legacy(9, "k", "other")])
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [_legacy(6, "dup", "b"), _legacy(6, "dup2", "b")])
    assert [p.id for p in read_publications(conn, limit=10)] == [5]
    assert _sequence(conn) == (5,)
    done = import_publications(conn, [_legacy(5, "k", "a"), _legacy(6, "new", "b")])
    assert [p.replayed for p in done] == [True, False]


def test_the_postgres_maximum_id_imports_and_only_later_appends_report_exhaustion(
    conn: sqlite3.Connection,
) -> None:
    imported = import_publications(conn, [_legacy(MAX_PUBLICATION_ID, "last", "a")])
    assert imported[0].id == MAX_PUBLICATION_ID
    assert latest_publication_id(conn) == MAX_PUBLICATION_ID
    assert import_publications(conn, [_legacy(MAX_PUBLICATION_ID, "last", "a")])[0].replayed
    with pytest.raises(PublicationIdExhaustedError):
        _ = _append(conn, "next", REF_A)
    assert [p.id for p in read_publications(conn, limit=10)] == [MAX_PUBLICATION_ID]


def test_runtime_types_are_strict_and_a_captured_rejection_changes_nothing(
    conn: sqlite3.Connection,
) -> None:
    _ = import_publications(conn, [_legacy(3, "ok", "a")])
    text_ref = cast("bytes", "r" * 32)
    offsetless = datetime(2026, 12, 12, tzinfo=_NoOffset())
    for bad in (
        StoredPublication(4, "s", "naive", NOW, runtime_source_key=text_ref),
        StoredPublication(4, "t", "sdk", offsetless, content="x"),
    ):
        with pytest.raises(ValueError):
            _ = import_publications(conn, [bad])
    assert _sequence(conn) == (3,)
    assert [p.id for p in read_publications(conn, limit=10)] == [3]
    assert _append(conn, "fresh", REF_B).id == 4


class _NoOffset(tzinfo):
    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None


def test_equal_wall_clock_in_a_repeated_dst_hour_is_two_instants(conn: sqlite3.Connection) -> None:
    zone = ZoneInfo("America/New_York")
    first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
    second = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
    one = StoredPublication(1, "k", "sdk", first, content="a")
    two = StoredPublication(1, "k", "sdk", second, content="a")
    assert import_publications(conn, [one])[0].created_at == first.astimezone(UTC)
    with pytest.raises(PublicationKeyConflictError):
        _ = import_publications(conn, [two])
    assert import_publications(conn, [one])[0].replayed


def test_unrepresentable_timestamp_rejects_the_whole_batch(conn: sqlite3.Connection) -> None:
    extreme = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))
    with pytest.raises(ValueError, match="UTC"):
        _ = import_publications(
            conn, [_legacy(1, "a", "x"), StoredPublication(2, "b", "sdk", extreme, content="x")]
        )
    assert read_publications(conn, limit=10) == []
    assert _append(conn, "fresh", REF_B).id == 1


def test_sdk_retry_with_a_new_clock_returns_the_original_publication(
    conn: sqlite3.Connection,
) -> None:
    first = append_publication_content(conn, "sdk-1", "hello", mode="sdk", created_at=NOW)
    later = NOW + timedelta(seconds=30)
    again = append_publication_content(conn, "sdk-1", "hello", mode="sdk", created_at=later)
    assert (again.id, again.replayed, again.created_at) == (first.id, True, NOW)
    ref = _append(conn, "turn-1", REF_A)
    assert (
        append_publication_reference(
            conn, "turn-1", REF_A, mode="naive", created_at=later
        ).created_at
        == ref.created_at
    )


def test_present_existence_ignores_absent_rows_and_the_seen_prefix(
    conn: sqlite3.Connection,
) -> None:
    assert not has_present_publication_after(conn, 0)
    _ = import_publications(conn, [_legacy(2, "gone")])
    assert not has_present_publication_after(conn, 0)
    _ = _append(conn, "turn-1", REF_A)
    assert has_present_publication_after(conn, 0)
    assert has_present_publication_after(conn, 2)
    assert not has_present_publication_after(conn, 3)
    _ = append_publication_content(conn, "sdk-1", "hi", mode="sdk", created_at=NOW)
    assert has_present_publication_after(conn, 3)
    assert latest_publication_id(conn) == 4


def test_present_reads_filter_before_the_limit_and_keep_ascending_output(
    conn: sqlite3.Connection,
) -> None:
    _ = import_publications(
        conn, [_legacy(1, "a", "one"), _legacy(2, "gone"), _legacy(3, "b", "three")]
    )
    _ = _append(conn, "ref", REF_A)
    _ = import_publications(conn, [_legacy(5, "gone2")])

    def ids(after_id: int, limit: int, *, newest: bool) -> list[int]:
        found = read_present_publications(conn, after_id=after_id, limit=limit, newest=newest)
        return [p.id for p in found]

    assert ids(0, 10, newest=False) == [1, 3, 4]
    assert ids(1, 1, newest=False) == [3]
    assert ids(0, 2, newest=True) == [3, 4]
    assert ids(3, 5, newest=True) == [4]
