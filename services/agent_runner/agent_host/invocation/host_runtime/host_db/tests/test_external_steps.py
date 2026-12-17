from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from base.agents.to_user.steps.model import EMPTY_STEPS, AgentSteps
from base.api_contracts.user_delivery import StepItemIn
from services.agent_runner.agent_host.invocation.host_runtime.host_db.external_agents import (
    ExternalAgentStore,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.migrate import (
    ensure_host_db,
    host_db_connection,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.outbox import (
    apply_peer_sync_batch,
    read_outbox_since,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db.schema import (
    HOST_SCHEMA_VERSION,
)

_T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_T1 = _T0 + timedelta(minutes=2)
_T2 = _T1 + timedelta(minutes=2)


def _seed_v10_db(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as conn:
        _ = conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL) STRICT"
        )
        _ = conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (10, '2026-12-15T10:00:00Z')"
        )
        conn.commit()


def test_v10_to_v11_migration_and_external_steps_roundtrip(tmp_path: Path) -> None:
    state_dir = tmp_path / "v10_state"
    state_dir.mkdir()
    db_path = state_dir / "host.db"
    _seed_v10_db(db_path)

    assert HOST_SCHEMA_VERSION == 14
    _ = ensure_host_db(state_dir, applied_at="2026-12-15T12:00:00Z")
    _ = ensure_host_db(state_dir, applied_at="2026-12-15T12:05:00Z")

    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009050"))
    store = ExternalAgentStore()
    with host_db_connection(db_path) as conn:
        assert conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall() == [(10,), (HOST_SCHEMA_VERSION,)]
        assert store.read_steps(conn, agent_uuid) == EMPTY_STEPS

        snap1 = store.write_steps(
            conn,
            agent_uuid=agent_uuid,
            items=[
                StepItemIn(title="Inspect", status="in_progress"),
                StepItemIn(title="Verify", status="pending"),
            ],
            now=_T0,
        )
        assert snap1.updated_at == _T0
        assert [s.status_changed_at for s in snap1.steps] == [_T0, _T0]

        snap2 = store.write_steps(
            conn,
            agent_uuid=agent_uuid,
            items=[
                StepItemIn(title="Inspect", status="done"),
                StepItemIn(title="Verify", status="pending"),
                StepItemIn(title="Wait sign-off", status="blocked", blocked_reason="Need review"),
            ],
            now=_T1,
            max_visible_items=4,
        )
        assert snap2.updated_at == _T1
        assert [s.status_changed_at for s in snap2.steps] == [_T1, _T0, _T1]
        assert snap2.max_visible_items == 4

        cleared = store.write_steps(conn, agent_uuid=agent_uuid, items=[], now=_T2)
        assert cleared.steps == []
        assert cleared.updated_at == _T2
        assert store.read_steps(conn, agent_uuid) == AgentSteps(steps=(), updated_at=_T2)


def test_external_steps_validation_and_peer_sync_convergence(tmp_path: Path) -> None:
    db_a = ensure_host_db(tmp_path / "mini" / "state")
    db_b = ensure_host_db(tmp_path / "air" / "state")
    store = ExternalAgentStore()
    agent_uuid = str(UUID("0190a000-0000-7000-8000-000000009051"))

    with host_db_connection(db_a) as conn_a:
        with pytest.raises(ValueError, match="timezone-aware"):
            _ = store.write_steps(
                conn_a,
                agent_uuid=agent_uuid,
                items=[],
                now=datetime(2026, 12, 15, 12, 0),  # noqa: DTZ001
            )
        with pytest.raises(ValueError, match="at most 30"):
            _ = store.write_steps(
                conn_a,
                agent_uuid=agent_uuid,
                items=[StepItemIn(title=f"Step {i}", status="pending") for i in range(31)],
                now=_T0,
            )

        _ = store.write_steps(
            conn_a,
            agent_uuid=agent_uuid,
            items=[StepItemIn(title="Old step", status="in_progress")],
            now=_T0,
        )
        old_events, _ = read_outbox_since(conn_a, since_seq=0)
        _ = store.write_steps(
            conn_a,
            agent_uuid=agent_uuid,
            items=[
                StepItemIn(title="Old step", status="done"),
                StepItemIn(title="Blocked step", status="blocked", blocked_reason="Waiting CI"),
            ],
            now=_T1,
        )
        new_events, _ = read_outbox_since(conn_a, since_seq=0)
        # Compact outbox retains only the latest external_steps event for this agent.
        assert len(new_events) == 1

    with host_db_connection(db_b) as conn_b:
        applied = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=new_events,
            latest_seq=0,
            observed_at="2026-12-15T12:05:00Z",
        )
        assert applied == len(new_events)
        # Replaying an older event must not overwrite the newer steps.
        _ = apply_peer_sync_batch(
            conn_b,
            peer_host="mini",
            events=old_events,
            latest_seq=0,
            observed_at="2026-12-15T12:06:00Z",
        )
        synced = store.read_steps(conn_b, agent_uuid)
        assert synced.updated_at == _T1
        assert [(s.title, s.status, s.blocked_reason) for s in synced.steps] == [
            ("Old step", "done", None),
            ("Blocked step", "blocked", "Waiting CI"),
        ]
