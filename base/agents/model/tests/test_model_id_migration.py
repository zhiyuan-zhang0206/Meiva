from __future__ import annotations

from typing import LiteralString, cast

import psycopg
from psycopg.types.json import Jsonb

from base.deploy.schema.migration_layout import MIGRATIONS_DIR
from base.deploy.schema.tests.migration_support import SCHEMA_SQL, throwaway_database

_MIGRATION = next(MIGRATIONS_DIR.rglob("20261209T062221_canonical-claude-model-ids.sql"))


def _seed(conn: psycopg.Connection) -> None:
    _ = conn.execute("INSERT INTO agents (id) VALUES (42), (43)")
    _ = conn.execute(
        "INSERT INTO agents_meta (id, status, machine, harness, config_overlay, birth_config) "
        "VALUES (42, 'idling', 'test', 'claude_code', %s, %s), "
        "(43, 'idling', 'test', 'codex', %s, %s)",
        (
            Jsonb({"llm_model": "claude-fable-5-2[1m]", "reasoning_effort": "high"}),
            Jsonb({"llm_model": "claude-fable-5-2[1M]"}),
            Jsonb({"llm_model": "gpt-6.1-sol"}),
            Jsonb({"auto_compact_fraction": 0.7}),
        ),
    )
    _ = conn.execute(
        "INSERT INTO user_settings (key, value) VALUES "
        "('behavior.spawn_model', %s), ('behavior.spawn_harness', %s)",
        (Jsonb("claude-fable-5-2[1m]"), Jsonb("claude_code")),
    )
    _ = conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source, status, payload) VALUES "
        "(42, 'native', 'restart', 'user', 'pending', %s), "
        "(42, 'deferred', 'restart', 'self', 'claimed', %s), "
        "(42, 'applied', 'restart', 'self', 'done', %s)",
        (
            Jsonb({"config_overlay": {"llm_model": "claude-fable-5-2[1m]"}}),
            Jsonb(
                {
                    "restart_transition": {
                        "target_harness": "claude_code",
                        "config_overlay": {"llm_model": "claude-fable-5-2[1m]"},
                    }
                }
            ),
            Jsonb({"config_overlay": {"llm_model": "claude-fable-5-2[1m]"}}),
        ),
    )


def test_stored_one_million_selectors_become_canonical_model_ids(db_url: str) -> None:
    _ = db_url
    with (
        throwaway_database("canonical_claude_model_ids") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        _ = conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        _seed(conn)

        _ = conn.execute(cast(LiteralString, _MIGRATION.read_text()))

        assert conn.execute(
            "SELECT id, config_overlay, birth_config FROM agents_meta ORDER BY id"
        ).fetchall() == [
            (
                42,
                {"llm_model": "claude-fable-5-2", "reasoning_effort": "high"},
                {"llm_model": "claude-fable-5-2"},
            ),
            (43, {"llm_model": "gpt-6.1-sol"}, {"auto_compact_fraction": 0.7}),
        ]
        assert conn.execute("SELECT key, value FROM user_settings ORDER BY key").fetchall() == [
            ("behavior.spawn_harness", "claude_code"),
            ("behavior.spawn_model", "claude-fable-5-2"),
        ]
        assert conn.execute(
            "SELECT content, payload FROM inbound_messages ORDER BY id"
        ).fetchall() == [
            ("native", {"config_overlay": {"llm_model": "claude-fable-5-2"}}),
            (
                "deferred",
                {
                    "restart_transition": {
                        "target_harness": "claude_code",
                        "config_overlay": {"llm_model": "claude-fable-5-2"},
                    }
                },
            ),
            ("applied", {"config_overlay": {"llm_model": "claude-fable-5-2[1m]"}}),
        ]
