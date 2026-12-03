# meiva:note
# The inspector's agents_meta read, against rows in the real database.

from __future__ import annotations

import psycopg
import pytest

from base.api_contracts.agent_contract import LivenessState
from base.db import Database
from gateway.inspect._live import db_rows_blocking
from gateway.inspect.tests.rows import returned_id


def _agent(conn: psycopg.Connection, *, liveness_state: str, harness: str = "meiva") -> int:
    agent_id = returned_id(conn, "INSERT INTO agents(label) VALUES ('liveness') RETURNING id")
    _ = conn.execute(
        "INSERT INTO agents_meta(id, spawner, status, machine, liveness_state, harness) "
        "VALUES (%s, 'user', 'idling', 'machine', %s, %s)",
        (agent_id, liveness_state, harness),
    )
    conn.commit()
    return agent_id


@pytest.mark.parametrize("state", ["online", "offline", "unknown"])
def test_inspector_parses_liveness_at_db_boundary(
    state: str, db_conn: psycopg.Connection, database: Database
) -> None:
    aid = _agent(db_conn, liveness_state=state)
    with database.pool(max_size=1) as pool:
        assert db_rows_blocking(pool, aid).liveness_state is LivenessState(state)


# meiva:note
# An agent's llm_model and reasoning_effort come from its own config (config_overlay over
# birth_config) regardless of harness.
@pytest.mark.parametrize("harness", ["meiva", "codex", "claude_code", "antigravity"])
def test_inspector_resolves_model_and_effort_from_config(
    harness: str, db_conn: psycopg.Connection, database: Database
) -> None:
    aid = _agent(db_conn, liveness_state="online", harness=harness)
    _ = db_conn.execute(
        'UPDATE agents_meta SET birth_config = \'{"llm_model": "gpt-6.1-sol", "reasoning_effort": "high"}\', '
        "config_overlay = '{}' WHERE id = %s",
        (aid,),
    )
    db_conn.commit()
    with database.pool(max_size=1) as pool:
        live = db_rows_blocking(pool, aid)
        assert live.config_overlay["llm_model"] == "gpt-6.1-sol"
        assert live.config_overlay["reasoning_effort"] == "high"

        _ = db_conn.execute(
            'UPDATE agents_meta SET config_overlay = \'{"llm_model": "claude-opus-4-6", "reasoning_effort": "medium"}\' '
            "WHERE id = %s",
            (aid,),
        )
        db_conn.commit()
        updated = db_rows_blocking(pool, aid)
        assert updated.config_overlay["llm_model"] == "claude-opus-4-6"
        assert updated.config_overlay["reasoning_effort"] == "medium"


# meiva:note
# An agent without config pins has no llm_model synthesized.
@pytest.mark.parametrize("harness", ["meiva", "codex"])
def test_agent_without_config_pins_keeps_empty_overlay(
    harness: str, db_conn: psycopg.Connection, database: Database
) -> None:
    aid = _agent(db_conn, liveness_state="online", harness=harness)
    db_conn.commit()
    with database.pool(max_size=1) as pool:
        assert "llm_model" not in db_rows_blocking(pool, aid).config_overlay


# meiva:note
# When config_overlay omits llm_model, the inspector surfaces birth_config's llm_model in overlay.
def test_inspector_surfaces_birth_config_model_when_overlay_omitted(
    db_conn: psycopg.Connection, database: Database
) -> None:
    aid = _agent(db_conn, liveness_state="online")
    _ = db_conn.execute(
        'UPDATE agents_meta SET birth_config = \'{"llm_model": "deepseek-flash"}\', '
        "config_overlay = '{}' WHERE id = %s",
        (aid,),
    )
    db_conn.commit()
    with database.pool(max_size=1) as pool:
        assert db_rows_blocking(pool, aid).config_overlay["llm_model"] == "deepseek-flash"


def test_inspector_schedule_placement_status(
    db_conn: psycopg.Connection, database: Database
) -> None:
    aid = _agent(db_conn, liveness_state="online")
    _ = db_conn.execute("INSERT INTO machines(name) VALUES ('box-ok'), ('box-down')")
    _ = db_conn.execute(
        "INSERT INTO machine_probe(machine_name, online, consecutive_failures) "
        "VALUES ('box-ok', TRUE, 0), ('box-down', FALSE, 2)"
    )
    _ = db_conn.execute(
        "INSERT INTO schedules(name, script, command, enabled, status, machine, owner_agent_id, "
        "trigger_kind, interval_seconds) VALUES "
        "('healthy-job', 'print(1)', 'python schedule.py', TRUE, 'scheduled', 'box-ok', %s, 'every', 300), "
        "('offline-job', 'print(1)', 'python schedule.py', TRUE, 'scheduled', 'box-down', %s, 'every', 300)",
        (aid, aid),
    )
    db_conn.commit()
    with database.pool(max_size=1) as pool:
        by_name = {s.name: s for s in db_rows_blocking(pool, aid).schedules}
        assert by_name["healthy-job"].placement_status == "ok"
        assert by_name["healthy-job"].placement_reason is None
        assert by_name["offline-job"].placement_status == "offline"
        assert (
            by_name["offline-job"].placement_reason
            == "machine 'box-down' is offline (2 failed probes)"
        )
