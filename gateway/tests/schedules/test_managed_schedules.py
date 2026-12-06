from __future__ import annotations

import psycopg
import pytest

from base.db.tests.identity_rows import create_agent
from gateway.tests.schedules.api_support import schedule_client


def _owner(db_conn: psycopg.Connection, machine: str = "owner-machine") -> int:
    owner = create_agent(db_conn)
    db_conn.execute(
        "INSERT INTO agents_meta (id, status, machine) VALUES (%s, 'idling', %s)",
        (owner, machine),
    )
    db_conn.commit()
    return owner


def _insert_schedule(
    db_conn: psycopg.Connection,
    *,
    name: str,
    owner_agent_id: int | None = None,
    owner_plugin: str | None = None,
    enabled: bool = True,
) -> int:
    row = db_conn.execute(
        "INSERT INTO schedules "
        "(name, description, script, command, enabled, status, machine, owner_agent_id, "
        "owner_plugin, trigger_kind, interval_seconds) "
        "VALUES (%s, 'desc', 'print(1)\n', 'python schedule.py', %s, %s, 'gateway', %s, %s, "
        "'every', 60) RETURNING id",
        (name, enabled, "scheduled" if enabled else "stopped", owner_agent_id, owner_plugin),
    ).fetchone()
    db_conn.commit()
    assert row is not None
    return int(row[0])


@pytest.mark.parametrize("name", ["memory-arbiter", "harness-cli-update:ubuntu"])
def test_builtin_schedule_is_managed_and_cannot_be_deleted(
    db_conn: psycopg.Connection, name: str
) -> None:
    sched_id = _insert_schedule(db_conn, name=name)

    with schedule_client() as client:
        listed = client.get("/api/schedules")
        assert listed.status_code == 200
        by_id = {item["id"]: item for item in listed.json()}
        assert by_id[sched_id]["managed"] is True

        detail = client.get(f"/api/schedules/{sched_id}")
        assert detail.status_code == 200
        assert detail.json()["managed"] is True

        delete_resp = client.delete(f"/api/schedules/{sched_id}")
        assert delete_resp.status_code == 409
        assert (
            delete_resp.json()["detail"]
            == f"cannot delete built-in schedule '{name}'; disable it instead"
        )


@pytest.mark.parametrize(
    ("action", "initial_enabled", "expected_enabled"),
    [
        ("stop", True, False),
        ("disable", True, False),
        ("start", False, True),
        ("enable", False, True),
        ("restart", True, True),
    ],
)
def test_builtin_schedule_allows_control_actions(
    db_conn: psycopg.Connection,
    action: str,
    initial_enabled: bool,
    expected_enabled: bool,
) -> None:
    sched_id = _insert_schedule(db_conn, name="memory-arbiter", enabled=initial_enabled)

    with schedule_client() as client:
        resp = client.post(f"/api/schedules/{sched_id}/{action}")
        assert resp.status_code == 200
        assert resp.json()["enabled"] is expected_enabled
        assert resp.json()["managed"] is True


def test_custom_cluster_and_agent_schedules_are_unmanaged_and_deletable(
    db_conn: psycopg.Connection,
) -> None:
    owner = _owner(db_conn)
    custom_id = _insert_schedule(db_conn, name="custom-cluster-job")
    agent_id = _insert_schedule(db_conn, name="memory-arbiter", owner_agent_id=owner)

    with schedule_client() as client:
        listed = client.get("/api/schedules")
        assert listed.status_code == 200
        by_id = {item["id"]: item for item in listed.json()}
        assert by_id[custom_id]["managed"] is False
        assert by_id[agent_id]["managed"] is False

        assert client.get(f"/api/schedules/{custom_id}").json()["managed"] is False
        assert client.get(f"/api/schedules/{agent_id}").json()["managed"] is False

        assert client.delete(f"/api/schedules/{custom_id}").status_code == 200
        assert client.delete(f"/api/schedules/{agent_id}").status_code == 200
