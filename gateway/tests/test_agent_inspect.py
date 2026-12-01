from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from gateway.tests.auth.gateway_config import gateway_test_client
from gateway.tests.support.runner_ops.ops_stub import (
    OpsReply,
    completed,
    expecting,
    failed,
    refused,
    runner_ops,
)


def _insert_agent_row(db: psycopg.Connection, label: str = "t") -> int:
    with db.cursor() as cur:
        cur.execute("INSERT INTO agents (label) VALUES (%s) RETURNING id", (label,))
        row = cur.fetchone()
    assert row is not None, "INSERT ... RETURNING must return one row"
    return row[0]


def _insert_agent(
    db: psycopg.Connection,
    *,
    status: str = "running",
    config_overlay: dict[str, object] | None = None,
    status_changed_s_ago: float | None = None,
) -> int:
    tid = _insert_agent_row(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO agents_meta (id, spawner, status, config_overlay) "
            "VALUES (%s, 'user', %s, %s::jsonb)",
            (tid, status, json.dumps(config_overlay) if config_overlay is not None else None),
        )
        if status_changed_s_ago is not None:
            cur.execute(
                "UPDATE agents_meta SET status_changed_at = now() - make_interval(secs => %s), "
                "       last_active_at = now() - make_interval(secs => %s) "
                "WHERE id = %s",
                (status_changed_s_ago, status_changed_s_ago, tid),
            )
    return tid


def test_inspect_unknown_agent_404(db_conn: psycopg.Connection) -> None:
    db_conn.commit()
    with gateway_test_client() as client:
        resp = client.get("/api/agents/999999/inspect/statistics")
    assert resp.status_code == 404


def test_inspect_live_returns_only_window_independent_fields(
    db_conn: psycopg.Connection,
) -> None:
    aid = _insert_agent(
        db_conn,
        status="idling",
        config_overlay={"llm_model": "claude-opus-4-8"},
    )
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET machine = 'runner-a' WHERE id = %s", (aid,))
    db_conn.commit()

    probe = completed(
        {"shells": [{"id": 5, "name": "live-shell", "created_at": None, "uptime_seconds": 42}]}
    )
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": expecting({"agent_id": aid}, probe)}),
        gateway_test_client() as client,
    ):
        response = client.get(f"/api/agents/{aid}/inspect/live")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "agent_id",
        "machine",
        "status",
        "liveness_state",
        "last_probe_at",
        "observation",
        "spawned_at",
        "background_work",
        "schedules",
        "config_overlay",
    }
    assert body["agent_id"] == aid
    assert body["machine"] == "runner-a"
    assert body["status"] == "idling"
    assert body["background_work"]["shells_available"] is True
    assert body["schedules"] == []
    assert body["observation"]["runtime_owner"] == "unknown"
    assert body["config_overlay"] == {"llm_model": "claude-opus-4-8"}
    assert body["background_work"]["tasks"] == [
        {
            "task_id": "shell:5",
            "shell_session_id": 5,
            "kind": "shell",
            "source": "platform",
            "harness": None,
            "label": "live-shell",
            "status": "running",
            "inspectable": True,
            "started_at": None,
            "uptime_seconds": 42,
            "expires_at": None,
        }
    ]
    assert {"cost", "stats", "tps", "activity"}.isdisjoint(body)


def test_inspect_live_unknown_agent_404(db_conn: psycopg.Connection) -> None:
    db_conn.commit()
    with gateway_test_client() as client:
        response = client.get("/api/agents/999999/inspect/live")
    assert response.status_code == 404


def test_inspect_live_probe_failure_is_unavailable_not_empty_success(
    db_conn: psycopg.Connection,
) -> None:
    aid = _insert_agent(db_conn)
    db_conn.commit()

    # meiva:note
    # the agent's machine is not registered anywhere
    with gateway_test_client() as client:
        response = client.get(f"/api/agents/{aid}/inspect/live")
    assert response.status_code == 200
    assert response.json()["background_work"]["tasks"] == []
    assert response.json()["background_work"]["shells_available"] is False


@pytest.mark.parametrize("malformed", [False, True])
def test_inspect_live_distinguishes_valid_empty_from_missing_shell_data(
    db_conn: psycopg.Connection, malformed: bool
) -> None:
    aid = _insert_agent(db_conn)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET machine = 'runner-a' WHERE id = %s", (aid,))
    db_conn.commit()

    probe = completed({} if malformed else {"shells": []})
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": probe}),
        gateway_test_client() as client,
    ):
        if malformed:
            with pytest.raises(KeyError, match="shells"):
                client.get(f"/api/agents/{aid}/inspect/live")
        else:
            response = client.get(f"/api/agents/{aid}/inspect/live")
            assert response.status_code == 200
            assert response.json()["background_work"]["tasks"] == []
            assert response.json()["background_work"]["shells_available"] is True


def test_inspect_config_overlay_roundtrips(db_conn: psycopg.Connection) -> None:
    aid = _insert_agent(
        db_conn,
        config_overlay={"llm_model": "claude-opus-4-8", "auto_compact_fraction": 0.7},
    )
    db_conn.commit()
    with gateway_test_client() as client:
        body = client.get(f"/api/agents/{aid}/inspect/live").json()
    assert body["agent_id"] == aid
    assert body["config_overlay"] == {
        "llm_model": "claude-opus-4-8",
        "auto_compact_fraction": 0.7,
    }
    assert isinstance(body["background_work"]["tasks"], list)


def test_inspect_null_config_overlay_is_empty_dict(db_conn: psycopg.Connection) -> None:
    aid = _insert_agent(db_conn, config_overlay=None)
    db_conn.commit()
    with gateway_test_client() as client:
        body = client.get(f"/api/agents/{aid}/inspect/live").json()
    assert body["config_overlay"] == {}


def test_inspect_shells_probed_on_agents_machine(db_conn: psycopg.Connection) -> None:
    aid = _insert_agent(db_conn)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET machine = 'runner-a' WHERE id = %s", (aid,))
    db_conn.commit()

    probe = completed(
        {"shells": [{"id": 5, "name": "desktop-remove", "created_at": None, "uptime_seconds": 42}]}
    )
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": expecting({"agent_id": aid}, probe)}),
        gateway_test_client() as client,
    ):
        body = client.get(f"/api/agents/{aid}/inspect/live").json()
    (task,) = body["background_work"]["tasks"]
    assert task["shell_session_id"] == 5
    assert task["label"] == "desktop-remove"
    assert task["uptime_seconds"] == 42


@pytest.mark.parametrize("name", ["page-preview", "schedule-check"])
def test_inspect_shells_carry_ttl_deadline_from_gateway_db(
    db_conn: psycopg.Connection, name: str
) -> None:
    launched = datetime.now(UTC) - timedelta(minutes=30)
    deadline = datetime.now(UTC) + timedelta(hours=2)

    aid = _insert_agent(db_conn)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET machine = 'runner-a' WHERE id = %s", (aid,))
        cur.execute(
            "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) VALUES (%s, %s, %s)",
            (aid, 5, deadline),
        )
    db_conn.commit()

    probe = completed(
        {
            "shells": [
                {"id": 5, "name": "dev-server", "created_at": None, "uptime_seconds": 42},
                {"id": 6, "name": name, "created_at": launched.isoformat(), "uptime_seconds": 1800},
            ]
        }
    )
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": probe}),
        gateway_test_client() as client,
    ):
        body = client.get(f"/api/agents/{aid}/inspect/live").json()
    by_id = {task["shell_session_id"]: task for task in body["background_work"]["tasks"]}
    assert datetime.fromisoformat(by_id[5]["expires_at"]) == deadline
    assert by_id[6]["expires_at"] is None


@pytest.mark.parametrize(
    "reply",
    [refused(404, "no ops here"), failed({"error": "unknown kind: shell_probe"})],
    ids=["unreachable", "failed-op"],
)
def test_inspect_shells_degrade_to_empty_when_the_runner_cannot_answer(
    db_conn: psycopg.Connection, reply: OpsReply
) -> None:
    aid = _insert_agent(db_conn)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE agents_meta SET machine = 'runner-a' WHERE id = %s", (aid,))
    db_conn.commit()

    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": reply}),
        gateway_test_client() as client,
    ):
        resp = client.get(f"/api/agents/{aid}/inspect/live")
    assert resp.status_code == 200
    assert resp.json()["background_work"]["tasks"] == []
    assert resp.json()["background_work"]["shells_available"] is False


@pytest.mark.parametrize("bad", ["5", "-1", "169", "abc", "24.5"])
def test_inspect_invalid_hours_422(db_conn: psycopg.Connection, bad: str) -> None:
    aid = _insert_agent(db_conn)
    db_conn.commit()
    with gateway_test_client() as client:
        resp = client.get(f"/api/agents/{aid}/inspect/statistics", params={"hours": bad})
    assert resp.status_code == 422


def test_inspect_live_and_roster_agree_on_active_owned_schedules(
    db_conn: psycopg.Connection,
) -> None:
    agent_a = _insert_agent(db_conn, status="idling")
    agent_b = _insert_agent(db_conn, status="idling")
    soon = datetime.now(UTC) + timedelta(minutes=5)
    later = datetime.now(UTC) + timedelta(minutes=30)

    def _insert_sched(
        name: str,
        *,
        status: str,
        enabled: bool = True,
        owner: int | None = None,
        creator: int | None = None,
        trigger_kind: str = "every",
        interval_seconds: int | None = 60,
        cron_expr: str | None = None,
        next_launch_at: datetime | None = None,
    ) -> int:
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO schedules "
                "(name, script, command, enabled, status, machine, owner_agent_id, "
                " created_by_agent_id, trigger_kind, interval_seconds, cron_expr, next_launch_at) "
                "VALUES (%s, 'pass', 'python schedule.py', %s, %s, 'gateway', %s, %s, %s, %s, %s, %s) "
                "RETURNING id",
                (
                    name,
                    enabled,
                    status,
                    owner,
                    creator,
                    trigger_kind,
                    interval_seconds,
                    cron_expr,
                    next_launch_at,
                ),
            )
            row = cur.fetchone()
        assert row is not None
        return row[0]

    _insert_sched("a-stopped", status="stopped", enabled=False, owner=agent_a, creator=agent_a)
    sched_later_id = _insert_sched(
        "a-sched-later",
        status="scheduled",
        owner=agent_a,
        creator=agent_b,
        next_launch_at=later,
    )
    _insert_sched(
        "a-sched-soon",
        status="scheduled",
        owner=None,
        creator=agent_a,
        trigger_kind="cron",
        interval_seconds=None,
        cron_expr="0 9 * * *",
        next_launch_at=soon,
    )
    error_id = _insert_sched("a-error", status="error", owner=agent_a, creator=agent_a)
    _insert_sched(
        "a-cluster-running",
        status="running",
        owner=None,
        creator=agent_a,
        next_launch_at=later,
    )
    running_id = _insert_sched("a-running", status="running", owner=agent_a)
    sched_owned_soon_id = _insert_sched(
        "a-owned-soon", status="scheduled", owner=agent_a, next_launch_at=soon
    )
    _insert_sched("a-completed", status="completed", owner=agent_a)
    _insert_sched("a-cancelled", status="cancelled", owner=agent_a)
    _insert_sched("b-owned", status="running", owner=agent_b, creator=agent_b)
    _insert_sched("b-cluster", status="scheduled", owner=None, creator=agent_b)
    _insert_sched("system-pure", status="scheduled", owner=None, creator=None)
    db_conn.commit()

    with gateway_test_client() as client:
        response = client.get(f"/api/agents/{agent_a}/inspect/live")
        roster = client.get("/api/agents/roster")

    assert response.status_code == 200, response.text
    assert roster.status_code == 200, roster.text
    schedules = response.json()["schedules"]
    assert [schedule["id"] for schedule in schedules] == [
        running_id,
        error_id,
        sched_owned_soon_id,
        sched_later_id,
    ]
    assert {schedule["owner_agent_id"] for schedule in schedules} == {agent_a}
    assert schedules[-1]["created_by_agent_id"] == agent_b
    (card,) = [row for row in roster.json()["agents"] if row["agent_id"] == agent_a]
    assert card["active_schedules_count"] == len(schedules)
