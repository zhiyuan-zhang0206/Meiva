from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver

from base.config import settings
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import db_config_from_settings
from base.host.exit_codes import hard_exit
from base.native_process.code_version import CodeVersion
from base.native_process.loaded_commit import LoadedCommit
from services.backup import checkpoint_verify, restore_drill


def _database_factory() -> Callable[[str], Database]:
    image = LoadedCommit.capture()
    version = CodeVersion(image)
    gate = ProcessDbGate(version=version.get, process="backup-verify-test", end_process=hard_exit)

    def for_url(url: str) -> Database:
        return Database(replace(db_config_from_settings(), db_url=url), gate=gate)

    return for_url


def _insert_agent(db_conn: psycopg.Connection) -> int:
    with db_conn.cursor() as cur:
        _ = cur.execute("INSERT INTO agents DEFAULT VALUES RETURNING id")
        row = cur.fetchone()
    assert row is not None
    db_conn.commit()
    return int(row[0])


def _insert_agent_meta(
    db_conn: psycopg.Connection,
    agent_id: int,
    *,
    harness: str = "meiva",
    last_active_at: datetime,
) -> None:
    with db_conn.cursor() as cur:
        _ = cur.execute(
            "INSERT INTO agents_meta (id, status, harness, last_active_at) "
            "VALUES (%s, 'idling', %s, %s)",
            (agent_id, harness, last_active_at),
        )
    db_conn.commit()


def _write_checkpoint(
    agent_id: int,
    *,
    ts: datetime,
    messages: list[HumanMessage] | None = None,
) -> None:
    checkpoint = empty_checkpoint()
    checkpoint["ts"] = ts.isoformat()
    stored_messages = (
        [HumanMessage(content="restored conversation")] if messages is None else messages
    )
    checkpoint["channel_values"] = {"messages": stored_messages}
    checkpoint["channel_versions"] = {"messages": "1", "__start__": "1"}
    with PostgresSaver.from_conn_string(settings.data_plane.db_url) as saver:
        _ = saver.put(
            config={"configurable": {"thread_id": str(agent_id), "checkpoint_ns": ""}},
            checkpoint=checkpoint,
            metadata={"source": "input", "step": 1, "parents": {}},
            new_versions={"messages": "1"},
        )


def test_verification_prioritizes_active_meiva_agents_from_agents_meta(
    db_conn: psycopg.Connection,
) -> None:
    base_ts = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    older_meiva = _insert_agent(db_conn)
    newer_meiva = _insert_agent(db_conn)
    newest_codex = _insert_agent(db_conn)

    _insert_agent_meta(db_conn, older_meiva, harness="meiva", last_active_at=base_ts)
    _insert_agent_meta(
        db_conn, newer_meiva, harness="meiva", last_active_at=base_ts + timedelta(minutes=5)
    )
    _insert_agent_meta(
        db_conn, newest_codex, harness="codex", last_active_at=base_ts + timedelta(minutes=10)
    )

    _write_checkpoint(older_meiva, ts=base_ts)
    _write_checkpoint(newer_meiva, ts=base_ts + timedelta(minutes=5))
    _write_checkpoint(newest_codex, ts=base_ts + timedelta(minutes=10))

    report = restore_drill.verify_restored_database(
        settings.data_plane.db_url, database_for_url=_database_factory()
    )

    assert report.sample_agent_id == newer_meiva
    assert report.sample_message_count == 1
    assert report.census.threads == 3


def test_verification_falls_back_when_agents_meta_candidates_have_no_messages(
    db_conn: psycopg.Connection,
) -> None:
    base_ts = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    unindexed_meiva = _insert_agent(db_conn)
    empty_meta_agent = _insert_agent(db_conn)
    no_ckpt_codex = _insert_agent(db_conn)

    _insert_agent_meta(db_conn, empty_meta_agent, harness="meiva", last_active_at=base_ts)
    _insert_agent_meta(
        db_conn, no_ckpt_codex, harness="codex", last_active_at=base_ts + timedelta(minutes=1)
    )

    _write_checkpoint(unindexed_meiva, ts=base_ts)
    _write_checkpoint(empty_meta_agent, ts=base_ts + timedelta(minutes=2), messages=[])

    report = restore_drill.verify_restored_database(
        settings.data_plane.db_url, database_for_url=_database_factory()
    )

    assert report.sample_agent_id == unindexed_meiva
    assert report.sample_message_count == 1
    assert report.census.threads == 2


def test_census_skips_external_harness_agents_without_checkpoints(
    db_conn: psycopg.Connection,
) -> None:
    base_ts = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    native_agent = _insert_agent(db_conn)
    external_only = _insert_agent(db_conn)

    _insert_agent_meta(db_conn, native_agent, harness="meiva", last_active_at=base_ts)
    _insert_agent_meta(
        db_conn, external_only, harness="antigravity", last_active_at=base_ts + timedelta(minutes=5)
    )
    _write_checkpoint(native_agent, ts=base_ts)

    census = checkpoint_verify.census_checkpoint_types(db_conn, threads=1)

    assert census.threads == 1
    assert census.failure() is None
    assert "langchain_core.messages.human.HumanMessage" in census.types
