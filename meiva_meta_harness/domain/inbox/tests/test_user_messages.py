from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from meiva_meta_harness.domain.inbox.user_messages import read_local_user_messages
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGENT_A = UUID("0198c1a0-0000-7000-8000-000000000101")
_AGENT_B = UUID("0198c1a0-0000-7000-8000-000000000102")


def _make_agent_db(
    root: Path,
    agent: UUID,
    rows: list[tuple[str, str, str, str, str | None]],
    *,
    label_override: tuple[bool, str | None] = (False, None),
) -> Path:
    db = root / str(agent) / "agent.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    AGENT_DB.ensure(db, darwin=False, timeout_s=2.0)
    with AGENT_DB.write(db, darwin=False, timeout_s=2.0) as conn:
        for idx, (kind, principal, key, content, received_at) in enumerate(rows, start=1):
            _ = conn.execute(
                """
                INSERT INTO host_inbox
                    (inbox_operation_id, principal, operation_key, digest, kind, content,
                     payload_json, delivery, received_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, 'steer', ?)
                """,
                (f"op-{agent}-{idx}", principal, key, f"digest-{idx}", kind, content, received_at),
            )
        has_override, override_value = label_override
        if has_override:
            _ = conn.execute(
                "INSERT INTO user_agent_label (singleton, label) VALUES (1, ?)",
                (override_value,),
            )
    return db


def test_filters_kinds_handles_z_and_offset_and_labels(tmp_path: Path) -> None:
    _ = _make_agent_db(
        tmp_path,
        _AGENT_A,
        [
            ("user", "user:demo", "k1", "first", "2026-12-26T01:00:00.100Z"),
            ("peer", "agent:other", "k2", "ignored-peer", "2026-12-26T01:01:00+00:00"),
            ("system_notice", "system", "k3", "ignored-sys", "2026-12-26T01:02:00+00:00"),
            ("question_answer", "user:demo", "k4", "answer", "2026-12-26T01:03:00.500+00:00"),
            ("user", "user:demo", "k5", "no-ts", None),
        ],
        label_override=(True, "Override Label"),
    )
    _ = _make_agent_db(
        tmp_path,
        _AGENT_B,
        [
            ("user", "user:demo", "k6", "cleared", "2026-12-26T01:02:30+00:00"),
        ],
        label_override=(True, None),
    )

    all_read = read_local_user_messages(
        tmp_path,
        birth_label=lambda agent: "Birth A" if agent == _AGENT_A else "Birth B",
    )
    assert [(m.agent, m.kind, m.text, m.label) for m in all_read.messages] == [
        (_AGENT_A, "user", "first", "Override Label"),
        (_AGENT_B, "user", "cleared", None),
        (_AGENT_A, "question_answer", "answer", "Override Label"),
    ]
    assert all_read.watermark == datetime(2026, 12, 26, 1, 3, 0, 500_000, tzinfo=UTC)

    # Strict `>` comparison across Z vs +00:00 and fractional seconds
    after = read_local_user_messages(
        tmp_path,
        since=datetime(
            2026, 12, 26, 1, 0, 0, 100_000, tzinfo=UTC
        ),  # time-bomb-ok: fixed fixture comparison
    )
    assert [m.text for m in after.messages] == ["cleared", "answer"]


def test_preserves_since_watermark_when_empty_and_limits_oldest_first(tmp_path: Path) -> None:
    _ = _make_agent_db(
        tmp_path,
        _AGENT_A,
        [
            ("user", "user:demo", "k1", "m1", "2026-12-26T02:00:01Z"),
            ("user", "user:demo", "k2", "m2", "2026-12-26T02:00:02Z"),
            ("user", "user:demo", "k3", "m3", "2026-12-26T02:00:03Z"),
        ],
    )

    page = read_local_user_messages(
        tmp_path,
        since=datetime(2026, 12, 26, 2, 0, 0, tzinfo=UTC),  # time-bomb-ok: fixed fixture comparison
        limit=2,
        birth_label=lambda _agent: "Birth Fallback",
    )
    assert [m.text for m in page.messages] == ["m1", "m2"]
    assert all(m.label == "Birth Fallback" for m in page.messages)
    assert page.watermark == datetime(2026, 12, 26, 2, 0, 2, tzinfo=UTC)

    future = datetime(2026, 12, 26, 5, 0, 0, tzinfo=UTC)
    empty = read_local_user_messages(tmp_path, since=future)
    assert empty.messages == ()
    assert empty.watermark == future


def test_skips_corrupt_non_uuid_and_stale_mtime_dbs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    non_uuid = tmp_path / "not-a-uuid"
    non_uuid.mkdir()
    _ = (non_uuid / "agent.db").write_bytes(b"ignored")

    corrupt = tmp_path / str(_AGENT_A)
    corrupt.mkdir()
    _ = (corrupt / "agent.db").write_bytes(b"not a sqlite database")

    good_db = _make_agent_db(
        tmp_path,
        _AGENT_B,
        [("user", "user:demo", "k1", "ok", "2026-12-26T03:00:00Z")],
    )

    with caplog.at_level("WARNING"):
        res = read_local_user_messages(tmp_path)
    assert [m.text for m in res.messages] == ["ok"]
    assert any(str(_AGENT_A) in rec.message for rec in caplog.records)

    old_ts = (datetime(2026, 12, 26, 3, 0, 0, tzinfo=UTC) - timedelta(hours=2)).timestamp()
    os.utime(good_db, (old_ts, old_ts))
    wal = good_db.with_name("agent.db-wal")
    if wal.exists():
        os.utime(wal, (old_ts, old_ts))
    skipped = read_local_user_messages(
        tmp_path,
        since=datetime(
            2026, 12, 26, 2, 50, 0, tzinfo=UTC
        ),  # time-bomb-ok: fixed fixture comparison
    )
    assert skipped.messages == ()
    assert skipped.watermark == datetime(2026, 12, 26, 2, 50, 0, tzinfo=UTC)
