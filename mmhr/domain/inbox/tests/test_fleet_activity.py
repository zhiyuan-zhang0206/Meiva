from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from mmhr.domain.inbox.fleet_activity import (
    MAX_TURN_WORK_SECONDS,
    read_local_fleet_activity,
)
from mmhr.storage.schemas.agent import AGENT_DB
from mmhr.storage.schemas.host import HOST_DB


def _uuid7_at(ts: datetime, suffix: int) -> UUID:
    ms = int(ts.timestamp() * 1000)
    value = (ms << 80) | (0x7 << 76) | (0x2 << 62) | suffix
    return UUID(int=value)


_BASE = datetime(2026, 12, 26, 1, 0, 0, tzinfo=UTC)
_OBSERVED = _BASE + timedelta(minutes=10)
_AGENT_A = _uuid7_at(_BASE + timedelta(minutes=1), 1)
_AGENT_B = _uuid7_at(_BASE + timedelta(minutes=2), 2)
_AGENT_EXCLUDED = _uuid7_at(_BASE + timedelta(minutes=3), 3)


def _make_agent_db(
    root: Path,
    agent: UUID,
    *,
    inbox: Sequence[tuple[str, str, str, str, str | None]] = (),
    turns: Sequence[tuple[str, str, str | None, str | None]] = (),
    background_turns: Sequence[tuple[str, str, str | None, str | None]] = (),
    open_turn: tuple[str, str] | None = None,
    usage: Sequence[tuple[str, int, int, int, int, int | None, float | None]] = (),
    label_override: tuple[bool, str | None] = (False, None),
) -> Path:
    db = root / str(agent) / "agent.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    AGENT_DB.ensure(db, darwin=False, timeout_s=2.0)
    with AGENT_DB.write(db, darwin=False, timeout_s=2.0) as conn:
        for idx, (kind, principal, key, content, received_at) in enumerate(inbox, start=1):
            _ = conn.execute(
                """
                INSERT INTO host_inbox
                    (inbox_operation_id, principal, operation_key, digest, kind, content,
                     payload_json, delivery, received_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, 'steer', ?)
                """,
                (f"op-{agent}-{idx}", principal, key, f"digest-{idx}", kind, content, received_at),
            )
        for origin, (turn_key, status, started_at, ended_at) in (
            *(("input", turn) for turn in turns),
            *(("harness", turn) for turn in background_turns),
        ):
            reason = "provider_failed" if status == "failed" else None
            _ = conn.execute(
                """
                INSERT INTO host_projected_turns
                    (turn_key, origin, status, result_json, failure_reason,
                     started_at, ended_at, projection_version)
                VALUES (?, ?, ?, '{}', ?, ?, ?, 1)
                """,
                (turn_key, origin, status, reason, started_at, ended_at),
            )
        if open_turn is not None:
            _ = conn.execute(
                """
                INSERT INTO host_open_turn
                    (singleton, harness, provider_turn_id, started_at, inbox_ids)
                VALUES (1, 'antigravity', 'open', ?, ?)
                """,
                open_turn,
            )
        for idx, (occurred_at, calls, tin, tout, treas, cread, cost) in enumerate(usage, start=1):
            _ = conn.execute(
                """
                INSERT INTO host_llm_usage_ledger
                    (call_id, turn_inbox_id, occurred_at, billing_mode, model, calls,
                     tokens_in, tokens_out, tokens_reasoning, cache_read, cost_usd, priced)
                VALUES (?, ?, ?, 'api', 'test-model', ?, ?, ?, ?, ?, ?, 1)
                """,
                (f"c-{agent}-{idx}", idx, occurred_at, calls, tin, tout, treas, cread, cost),
            )
        has_override, override_value = label_override
        if has_override:
            _ = conn.execute(
                "INSERT INTO user_agent_label (singleton, label) VALUES (1, ?)",
                (override_value,),
            )
    return db


def _make_host_db(root: Path, agents: list[UUID]) -> Path:
    db = root / "host.db"
    HOST_DB.ensure(db, darwin=False, timeout_s=2.0)
    with HOST_DB.write(db, darwin=False, timeout_s=2.0) as conn:
        for pos, agent in enumerate(agents, start=1):
            _ = conn.execute(
                "INSERT INTO host_agent_registry (agent_uuid, runner, entry_json, position) "
                "VALUES (?, 'host', '{}', ?)",
                (str(agent), pos),
            )
    return db


def test_single_window_aggregates_all_metrics_and_excludes_agents(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    host_db = _make_host_db(tmp_path, [_AGENT_A, _AGENT_B, _AGENT_EXCLUDED])
    _ = _make_agent_db(
        agents_dir,
        _AGENT_A,
        inbox=[
            ("user", "user:demo", "k1", "hello", "2026-12-26T01:00:00.500Z"),
            ("system_notice", "system", "k2", "sys", "2026-12-26T01:01:00+00:00"),
            ("question_answer", "user:demo", "k3", "ans", "2026-12-26T01:03:00+00:00"),
        ],
        turns=[
            ("t1", "completed", "2026-12-26T01:00:00Z", "2026-12-26T01:00:30+00:00"),
            ("t2", "failed", "2026-12-25T20:00:00Z", "2026-12-26T01:04:00Z"),
        ],
        usage=[
            ("2026-12-26T01:01:00.250+00:00", 2, 100, 40, 10, None, None),
            ("2026-12-26T01:02:00Z", 1, 50, 20, 5, 30, 0.1234567),
        ],
        label_override=(True, "Alpha"),
    )
    _ = _make_agent_db(
        agents_dir,
        _AGENT_B,
        turns=[("t3", "interrupted", "2026-12-26T01:05:00Z", "2026-12-26T01:04:00Z")],
        usage=[("2026-12-26T01:05:00Z", 1, 20, 10, 0, 5, 0.5)],
    )
    _ = _make_agent_db(
        agents_dir,
        _AGENT_EXCLUDED,
        inbox=[("user", "user:demo", "ke", "skip", "2026-12-26T01:02:00Z")],
        turns=[("te", "failed", "2026-12-26T01:02:00Z", "2026-12-26T01:03:00Z")],
        usage=[("2026-12-26T01:02:00Z", 9, 999, 999, 999, 999, 99.0)],
    )

    res = read_local_fleet_activity(
        agents_dir,
        host_db_path=host_db,
        since=_BASE,
        observed_at=_OBSERVED,
        exclude_agents=frozenset({_AGENT_EXCLUDED}),
    )
    assert res.effective_until == _OBSERVED
    assert [m.text for m in res.messages] == ["hello", "ans"]
    assert (
        res.metrics.user_messages,
        res.metrics.spawned_agents,
        res.metrics.turns,
        res.metrics.failed_turns,
        res.metrics.model_calls,
        res.metrics.tokens_in,
        res.metrics.tokens_out,
        res.metrics.tokens_reasoning,
        res.metrics.cache_read,
        res.metrics.messages_truncated,
    ) == (2, 2, 3, 2, 4, 170, 70, 15, 35, False)
    # t1=30s, t2 clamped to 7200s, t3 negative clamped to 0s
    assert res.metrics.active_work_seconds == pytest.approx(30.0 + MAX_TURN_WORK_SECONDS)
    assert res.metrics.cost_usd == pytest.approx(0.623457)
    assert [a.agent for a in res.top_agents] == [_AGENT_B, _AGENT_A]
    assert [s.turn_key for s in res.failed_turns] == ["t3", "t2"]


def test_inline_question_pairs_only_with_the_next_user_input(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    db = _make_agent_db(
        agents_dir,
        _AGENT_A,
        inbox=[
            ("user", "user:demo", "prior", "Plan it", "2026-12-26T00:59:00Z"),
            ("system_notice", "system", "note", "note", "2026-12-26T01:00:00Z"),
            ("user", "user:demo", "first", "Yes", "2026-12-26T01:01:00Z"),
            ("user", "user:demo", "second", "Yes", "2026-12-26T01:01:20Z"),
            ("question_answer", "user:demo", "card", "Yes", "2026-12-26T01:02:00Z"),
            ("user", "user:demo", "after-card", "Yes", "2026-12-26T01:03:00Z"),
            ("user", "user:demo", "after-visible", "Yes", "2026-12-26T01:04:00Z"),
            ("user", "user:demo", "at-tie", "Yes", "2026-12-26T01:05:00.123456Z"),
            ("user", "user:demo", "after-tie", "Yes", "2026-12-26T01:06:00Z"),
        ],
    )
    _ = _make_agent_db(
        agents_dir,
        _AGENT_B,
        inbox=[("user", "user:demo", "other", "Yes", "2026-12-26T01:00:30Z")],
    )
    replies = [
        (
            "2026-12-26T00:59:50+00:00",
            "MEIVA_DISPLAY_TO_USER\n\u8981\u4e0d\u8981\u6211\u73b0\u5728\u5f00\u59cb\uff1f",
            "prefix",
        ),
        ("2026-12-26T01:00:10Z", "MEIVA_HIDE_FROM_USER\nStill working.", None),
        ("2026-12-26T01:01:45Z", "Should I proceed?", "naive"),
        ("2026-12-26T01:03:20Z", "Would you like me to continue?", "bridge"),
        ("2026-12-26T01:03:35Z", "MEIVA_DISPLAY_TO_USER\nIt is done.", "prefix"),
        ("2026-12-26T01:04:05Z", "MEIVA_HIDE_FROM_USER\nShould I proceed?", "prefix"),
        ("2026-12-26T01:05:00.123456Z", "Please confirm whether I should proceed.", "naive"),
        # Late projection still uses the timestamp of the actual reply.
        ("2026-12-26T01:03:10Z", "Should I change it?", "naive"),
        ("2026-12-26T01:07:00Z", "Should I deploy?", "naive"),
    ]
    with AGENT_DB.write(db, darwin=False, timeout_s=2.0) as conn:
        for number, (timestamp, payload, mode) in enumerate(replies, start=1):
            _ = conn.execute(
                """
                INSERT INTO timeline_items
                    (rev, item_id, kind, status, payload, created_at, meta_json)
                VALUES (1, ?, 'assistant_message', 'completed', ?, ?,
                        CASE WHEN ? IS NULL THEN '{}' ELSE json_object('reply_mode', ?) END)
                """,
                (f"reply-{number}", payload, timestamp, mode, mode),
            )

    window = read_local_fleet_activity(agents_dir, since=_BASE, observed_at=_OBSERVED)
    assert [(m.operation_key, m.after_inline_question) for m in window.messages] == [
        ("other", False),
        ("first", True),
        ("second", False),
        ("card", False),
        ("after-card", False),
        ("after-visible", False),
        ("at-tie", False),
        ("after-tie", True),
    ]

    # Starting a new page after the first reply must not pair it with a spent prompt.
    since = _BASE + timedelta(minutes=1)
    next_page = read_local_fleet_activity(
        agents_dir, since=since, observed_at=_OBSERVED, exclude_agents=frozenset({_AGENT_B})
    )
    assert [(m.operation_key, m.after_inline_question) for m in next_page.messages] == [
        ("second", False),
        ("card", False),
        ("after-card", False),
        ("after-visible", False),
        ("at-tie", False),
        ("after-tie", True),
    ]


def _failed_keys(tmp_path: Path) -> tuple[int, int, list[tuple[str, str]]]:
    res = read_local_fleet_activity(tmp_path / "agents", since=_BASE, observed_at=_OBSERVED)
    assert res.metrics.failed_turns == sum(agent.failed_turns for agent in res.top_agents)
    samples = [(sample.turn_key, sample.status) for sample in res.failed_turns]
    return res.metrics.turns, res.metrics.failed_turns, samples


@pytest.mark.parametrize(
    "next_input_started",
    # The input is recorded while the last tool still runs, or just after that tool's row.
    ["2026-12-26T01:01:50Z", "2026-12-26T01:02:13Z"],
)
@pytest.mark.parametrize("next_input_is_open", [False, True])
def test_a_background_turn_cut_short_by_a_new_input_is_not_a_failure(
    tmp_path: Path, next_input_started: str, next_input_is_open: bool
) -> None:
    closed = [("next", "completed", next_input_started, "2026-12-26T01:04:00Z")]
    _ = _make_agent_db(
        tmp_path / "agents",
        _AGENT_A,
        turns=[] if next_input_is_open else closed,
        background_turns=[("bg", "interrupted", "2026-12-26T01:01:00Z", "2026-12-26T01:02:00Z")],
        open_turn=(next_input_started, "[7]") if next_input_is_open else None,
    )
    assert _failed_keys(tmp_path) == (1 if next_input_is_open else 2, 0, [])


def test_real_failures_and_cuts_still_count_next_to_a_new_input(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    _ = _make_agent_db(
        agents_dir,
        _AGENT_A,
        turns=[
            ("before", "completed", "2026-12-26T01:00:10Z", "2026-12-26T01:00:50Z"),
            ("cut-input", "interrupted", "2026-12-26T01:02:05Z", "2026-12-26T01:02:20Z"),
            ("after", "completed", "2026-12-26T01:02:25Z", "2026-12-26T01:03:00Z"),
        ],
        background_turns=[
            ("bg-failed", "failed", "2026-12-26T01:01:00Z", "2026-12-26T01:02:00Z"),
            # Only turns without an input follow within the window.
            ("bg-cut", "interrupted", "2026-12-26T01:03:10Z", "2026-12-26T01:03:20Z"),
            ("bg-next", "completed", "2026-12-26T01:03:30Z", "2026-12-26T01:03:40Z"),
        ],
        open_turn=("2026-12-26T01:03:45Z", "[]"),
    )
    _ = _make_agent_db(
        agents_dir,
        _AGENT_B,
        turns=[("resumed", "completed", "2026-12-26T01:02:31Z", "2026-12-26T01:03:00Z")],
        background_turns=[
            ("bg-late", "interrupted", "2026-12-26T01:01:00Z", "2026-12-26T01:02:00Z")
        ],
    )
    assert _failed_keys(tmp_path) == (
        8,
        4,
        [
            ("bg-cut", "interrupted"),
            ("cut-input", "interrupted"),
            ("bg-late", "interrupted"),
            ("bg-failed", "failed"),
        ],
    )


def test_zero_messages_advances_watermark_and_include_messages_false_keeps_count(
    tmp_path: Path,
) -> None:
    agents_dir = tmp_path / "agents"
    host_db = _make_host_db(tmp_path, [_AGENT_A])
    _ = _make_agent_db(
        agents_dir,
        _AGENT_A,
        turns=[("t1", "completed", "2026-12-26T01:01:00Z", "2026-12-26T01:02:00Z")],
        usage=[("2026-12-26T01:02:00Z", 1, 10, 5, 0, 0, 0.01)],
    )
    res = read_local_fleet_activity(
        agents_dir,
        host_db_path=host_db,
        since=_BASE,
        observed_at=_OBSERVED,
    )
    assert res.messages == ()
    assert res.metrics.user_messages == 0
    assert res.metrics.spawned_agents == 1
    assert res.metrics.turns == 1
    assert res.effective_until == _OBSERVED

    _ = _make_agent_db(
        agents_dir,
        _AGENT_B,
        inbox=[("user", "user:demo", "k1", "hidden-body", "2026-12-26T01:03:00Z")],
    )
    no_bodies = read_local_fleet_activity(
        agents_dir,
        host_db_path=host_db,
        since=_BASE,
        observed_at=_OBSERVED,
        include_messages=False,
    )
    assert no_bodies.messages == ()
    assert no_bodies.metrics.user_messages == 1


def test_truncation_caps_effective_until_for_all_metrics(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    _ = _make_agent_db(
        agents_dir,
        _AGENT_A,
        inbox=[
            ("user", "user:demo", "k1", "m1", "2026-12-26T01:01:00Z"),
            ("user", "user:demo", "k2", "m2", "2026-12-26T01:02:00.500+00:00"),
            ("user", "user:demo", "k3", "m3", "2026-12-26T01:05:00Z"),
        ],
        turns=[
            ("in-window", "completed", "2026-12-26T01:01:00Z", "2026-12-26T01:02:00+00:00"),
            ("after-cap", "completed", "2026-12-26T01:02:00Z", "2026-12-26T01:02:01Z"),
        ],
        usage=[
            ("2026-12-26T01:02:00.500+00:00", 1, 10, 5, 0, 0, 0.1),
            ("2026-12-26T01:02:00.600+00:00", 1, 99, 99, 0, 0, 9.9),
        ],
    )
    page1 = read_local_fleet_activity(
        agents_dir,
        since=_BASE,
        observed_at=_OBSERVED,
        limit_per_host=2,
    )
    assert page1.metrics.messages_truncated is True
    assert page1.effective_until == datetime(2026, 12, 26, 1, 2, 0, 500_000, tzinfo=UTC)
    assert [m.text for m in page1.messages] == ["m1", "m2"]
    assert page1.metrics.turns == 1
    assert page1.metrics.model_calls == 1
    assert page1.metrics.cost_usd == pytest.approx(0.1)

    page2 = read_local_fleet_activity(
        agents_dir,
        since=page1.effective_until,
        observed_at=_OBSERVED,
        limit_per_host=2,
    )
    assert page2.metrics.messages_truncated is False
    assert page2.effective_until == _OBSERVED
    assert [m.text for m in page2.messages] == ["m3"]
    assert page2.metrics.turns == 1
    assert page2.metrics.model_calls == 1
    assert page2.metrics.cost_usd == pytest.approx(9.9)


def test_skips_corrupt_and_stale_mtime_dbs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    agents_dir = tmp_path / "agents"
    corrupt = agents_dir / str(_AGENT_A)
    corrupt.mkdir(parents=True)
    _ = (corrupt / "agent.db").write_bytes(b"corrupt")

    good = _make_agent_db(
        agents_dir,
        _AGENT_B,
        inbox=[("user", "user:demo", "k1", "ok", "2026-12-26T01:02:00Z")],
    )
    with caplog.at_level("WARNING"):
        res = read_local_fleet_activity(agents_dir, observed_at=_OBSERVED)
    assert [m.text for m in res.messages] == ["ok"]
    assert any(str(_AGENT_A) in rec.message for rec in caplog.records)

    old_ts = (_BASE - timedelta(hours=2)).timestamp()
    os.utime(good, (old_ts, old_ts))
    wal = good.with_name("agent.db-wal")
    if wal.exists():
        os.utime(wal, (old_ts, old_ts))
    skipped = read_local_fleet_activity(agents_dir, since=_BASE, observed_at=_OBSERVED)
    assert skipped.messages == ()
    assert skipped.effective_until == _OBSERVED
