import time
from typing import cast

import psycopg
import pytest

from base.agents.observation.harness_background import (
    AgentHarnessBackground,
    write_harness_background_sync,
)
from base.agents.observation.shell_counts import write_shell_counts_sync
from base.api_contracts.agent_contract import Harness
from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import recorded_events
from base.lm.harness.session import BackgroundItem, BackgroundKind
from gateway.inspect.schemas import (
    AgentInspectLive,
    BackgroundTaskUnavailable,
    ShellTaskDetail,
)
from gateway.tests.auth.gateway_config import (
    GatewayTestClient,
    anonymous_gateway_client,
    gateway_test_client,
)
from gateway.tests.support.runner_ops.ops_stub import (
    OpsCall,
    OpsReply,
    Responder,
    completed,
    runner_ops,
)


def _agent(db: psycopg.Connection, harness: Harness) -> int:
    row = db.execute("INSERT INTO agents(label) VALUES ('fixture') RETURNING id").fetchone()
    assert row is not None
    agent_id = cast(int, row[0])
    _ = db.execute(
        "INSERT INTO agents_meta(id, spawner, status, machine, harness) "
        "VALUES (%s, 'user', 'idling', 'runner-a', %s)",
        (agent_id, harness.value),
    )
    db.commit()
    return agent_id


@pytest.mark.parametrize("harness", list(Harness))
def test_inspector_lists_shells_and_resolves_only_member_shells(
    db_conn: psycopg.Connection, harness: Harness
) -> None:
    parent = _agent(db_conn, harness)
    base = f"/api/agents/{parent}/inspect"
    probe = completed({"shells": [{"id": 7, "name": "watcher", "uptime_seconds": 6}]})
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": probe}),
        gateway_test_client() as client,
    ):
        response = client.get(f"{base}/live")
        assert response.status_code == 200, response.text
        work = AgentInspectLive.model_validate_json(response.content).background_work
        assert work.shells_available
        assert [task.task_id for task in work.tasks] == ["shell:7"]
        assert work.meiva_workers == []

        route = f"{base}/background-tasks"
        detail = client.get(f"{route}/shell:7")
        assert detail.headers["cache-control"] == "no-store"
        shell = ShellTaskDetail.model_validate_json(detail.content)
        assert shell.shell_session_id == 7
        assert shell.task == work.tasks[0]
        assert client.get(f"{route}/shell:8").status_code == 404
        assert client.get(f"{route}/subagent:fixture").status_code == 422


def test_shell_detail_offline_and_unauthorized(db_conn: psycopg.Connection) -> None:
    agent_id = _agent(db_conn, Harness.MEIVA)
    url = f"/api/agents/{agent_id}/inspect/background-tasks/shell:7"
    with anonymous_gateway_client() as client:
        assert client.get(url).status_code == 401
    with gateway_test_client() as client:
        result = BackgroundTaskUnavailable.model_validate_json(client.get(url).content)
        assert result.reason == "offline"


def _assert_inspector_workers(
    client: GatewayTestClient,
    parent: int,
    *,
    active: set[int],
    shelled: int,
    scheduled: int,
    relay: int,
) -> None:
    response = client.get(f"/api/agents/{parent}/inspect/live")
    assert response.status_code == 200, response.text
    live = AgentInspectLive.model_validate_json(response.content)
    workers = live.background_work.meiva_workers
    assert {worker.id for worker in workers} == active
    assert {worker.id: worker.active_workers_count for worker in workers}[relay] == 1
    assert {worker.id: worker.active_shells_count for worker in workers}[shelled] == 2
    assert {worker.id: worker.active_schedules_count for worker in workers}[scheduled] == 1


def test_directory_and_inspector_batch_workers_across_visibility(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    (
        parent,
        running,
        shelled,
        scheduled,
        idle,
        relay,
        leaf,
        visible,
        visible_hidden_leaf,
        ended,
    ) = [_agent(db_conn, Harness.MEIVA) for _ in range(10)]
    _ = db_conn.execute(
        "UPDATE agents_meta SET spawner = %s WHERE id = ANY(%s)",
        (f"agent:{parent}", [running, shelled, scheduled, idle, relay, visible, ended]),
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET spawner = %s WHERE id = %s", (f"agent:{relay}", leaf)
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET spawner = %s WHERE id = %s",
        (f"agent:{visible}", visible_hidden_leaf),
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET display_to_user = FALSE WHERE id = ANY(%s)",
        ([running, shelled, scheduled, idle, relay, leaf, visible_hidden_leaf, ended],),
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET status = 'running' WHERE id = ANY(%s)",
        ([running, leaf, visible, visible_hidden_leaf],),
    )
    _ = db_conn.execute(
        "INSERT INTO schedules (name, script, command, machine, owner_agent_id, "
        "trigger_kind, interval_seconds, enabled, status) "
        "VALUES ('enabled', '', 'pass', 'runner-a', %s, 'every', 60, TRUE, 'scheduled'), "
        "('disabled', '', 'pass', 'runner-a', %s, 'every', 60, FALSE, 'scheduled'), "
        "('child-active', '', 'pass', 'runner-a', %s, 'every', 60, TRUE, 'scheduled'), "
        "('child-completed', '', 'pass', 'runner-a', %s, 'every', 60, TRUE, 'completed'), "
        "('child-cancelled', '', 'pass', 'runner-a', %s, 'every', 60, TRUE, 'cancelled'), "
        "('child-disabled', '', 'pass', 'runner-a', %s, 'every', 60, FALSE, 'scheduled'), "
        "('visible-active', '', 'pass', 'runner-a', %s, 'every', 60, TRUE, 'scheduled')",
        (parent, parent, scheduled, idle, idle, idle, visible),
    )
    db_conn.commit()
    assert write_shell_counts_sync(event_bus, "runner-a", {parent: 1, shelled: 2, visible: 1})
    with (
        runner_ops(
            db_conn,
            "runner-a",
            {"shell_probe": completed({"shells": []})},
        ) as runner,
        gateway_test_client() as client,
    ):
        page = client.get("/api/agents", params={"limit": 1, "query": f"#{parent}"})
        assert page.status_code == 200, page.text
        assert runner.calls_of("shell_counts") == []
        (card,) = page.json()["agents"]
        assert (
            card["active_schedules_count"],
            card["active_shells_count"],
            card["active_workers_count"],
        ) == (1, 1, 4)
        roster = client.get("/api/agents/roster")
        assert roster.status_code == 200, roster.text
        roster_by_id = {row["agent_id"]: row for row in roster.json()["agents"]}
        assert roster_by_id[parent]["active_workers_count"] == 4
        assert roster_by_id[visible]["active_workers_count"] == 1
        _assert_inspector_workers(
            client,
            parent,
            active={running, shelled, scheduled, relay},
            shelled=shelled,
            scheduled=scheduled,
            relay=relay,
        )
        visible_live = AgentInspectLive.model_validate_json(
            client.get(f"/api/agents/{visible}/inspect/live").content
        )
        assert [worker.id for worker in visible_live.background_work.meiva_workers] == [
            visible_hidden_leaf
        ]
        assert runner.calls_of("shell_counts") == []
        assert runner.payloads("shell_probe") == [{"agent_id": parent}, {"agent_id": visible}]


def test_roster_and_directory_skip_rpc_fanout_when_runners_are_slow_or_offline(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    online_agent = _agent(db_conn, Harness.MEIVA)
    slow_agent = _agent(db_conn, Harness.MEIVA)
    _ = db_conn.execute(
        "UPDATE agents_meta SET machine = 'runner-slow' WHERE id = %s",
        (slow_agent,),
    )
    _ = db_conn.execute(
        "INSERT INTO machines (name, role, gateway_url) "
        "VALUES ('runner-offline', ARRAY['agent-runner'], 'http://192.0.2.1:9') "
        "ON CONFLICT (name) DO UPDATE SET role = EXCLUDED.role, gateway_url = EXCLUDED.gateway_url"
    )
    db_conn.commit()
    assert write_shell_counts_sync(event_bus, "runner-a", {online_agent: 3})

    def slow_counts(machine: str) -> Responder:
        def _reply(_call: OpsCall) -> OpsReply:
            time.sleep(5.0)
            return completed({"machine": machine, "counts": {}})

        return _reply

    with (
        runner_ops(
            db_conn,
            "runner-a",
            {"shell_counts": slow_counts("runner-a")},
        ) as online_runner,
        runner_ops(
            db_conn,
            "runner-slow",
            {"shell_counts": slow_counts("runner-slow")},
        ) as slow_runner,
        gateway_test_client() as client,
    ):
        roster = client.get("/api/agents/roster")
        directory = client.get("/api/agents")

    assert roster.status_code == 200, roster.text
    assert directory.status_code == 200, directory.text
    assert online_runner.calls == []
    assert slow_runner.calls == []
    roster_by_id = {row["agent_id"]: row for row in roster.json()["agents"]}
    assert roster_by_id[online_agent]["active_shells_count"] == 3
    assert roster_by_id[slow_agent]["active_shells_count"] == 0


def test_visibility_patch_broadcasts_changes_and_rejects_coercion(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    target = _agent(db_conn, Harness.MEIVA)
    path = f"/api/agents/{target}/visibility"
    with gateway_test_client() as client:
        assert client.patch(path, json={"display_to_user": "false"}).status_code == 422
        assert client.patch(path, json={"display_to_user": 1}).status_code == 422
        assert (
            client.patch(
                f"/api/agents/{target + 1}/visibility", json={"display_to_user": True}
            ).status_code
            == 404
        )
        with recorded_events(event_bus) as received:
            for visible in (False, False, True):
                response = client.patch(path, json={"display_to_user": visible})
                assert response.json() == {"display_to_user": visible, "supported": True}
                assert db_conn.execute(
                    "SELECT display_to_user FROM agents_meta WHERE id = %s", (target,)
                ).fetchone() == (visible,)
        assert [event["agent_id"] for event in received if event["role"] == "agent_updated"] == [
            target,
            target,
        ]


def test_release_routes_to_the_home_runner(db_conn: psycopg.Connection) -> None:
    target = _agent(db_conn, Harness.CODEX)
    route = f"/api/agents/{target}/release"
    body = {"hide": True, "message": "Close resources", "source": "agent:27"}
    receipt = {
        "status": "idling",
        "visibility_supported": True,
        "killed_shell_ids": [0, 2],
        "cancelled_schedule_ids": [1],
    }
    with (
        runner_ops(db_conn, "runner-a", {"lifecycle": completed(receipt)}) as runner,
        gateway_test_client() as client,
    ):
        assert client.post(route, json={"hide": "true"}).status_code == 422
        response = client.post(route, json=body)
        assert response.status_code == 200, response.text
        assert response.json() == receipt
        assert runner.payloads("lifecycle") == [{"path": route, "body": body}]


def _seed_harness_background_fixture(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> tuple[int, int]:
    parent = _agent(db_conn, Harness.ANTIGRAVITY)
    hidden_child = _agent(db_conn, Harness.CODEX)
    _ = db_conn.execute(
        "UPDATE agents_meta SET spawner = %s, display_to_user = FALSE WHERE id = %s",
        (f"agent:{parent}", hidden_child),
    )
    _ = db_conn.execute(
        "INSERT INTO schedules (name, script, command, machine, owner_agent_id, "
        "trigger_kind, interval_seconds, enabled, status) "
        "VALUES ('db-sched', '', 'pass', 'runner-a', %s, 'every', 60, TRUE, 'scheduled')",
        (parent,),
    )
    db_conn.commit()
    now = time.time()
    assert write_shell_counts_sync(event_bus, "runner-a", {parent: 1})
    assert write_harness_background_sync(
        event_bus,
        "runner-a",
        {
            parent: AgentHarnessBackground(
                harness="antigravity",
                items=(
                    BackgroundItem(
                        BackgroundKind.COMMAND,
                        "pnpm test --watch",
                        item_id="task-7128",
                        started_at=now - 30,
                    ),
                    BackgroundItem(
                        BackgroundKind.AGENT,
                        "Codebase Researcher",
                        item_id="conv-abc",
                        started_at=now - 15,
                        active_workers_count=2,
                    ),
                    BackgroundItem(
                        BackgroundKind.SCHEDULE,
                        "Poll CI in 5m",
                        until=now + 300,
                        item_id="sched-1",
                    ),
                    BackgroundItem(
                        BackgroundKind.CRON,
                        "recurring cron `*/10 * * * *`: check deploy",
                        until=now + 3600,
                        item_id="cron-1",
                    ),
                    BackgroundItem(
                        BackgroundKind.WAKEUP,
                        "expired wakeup",
                        until=now - 60,
                        item_id="wake-old",
                    ),
                    BackgroundItem(BackgroundKind.TURN, "self turn"),
                ),
            ),
            hidden_child: AgentHarnessBackground(
                harness="codex",
                items=(
                    BackgroundItem(
                        BackgroundKind.COMMAND,
                        "cargo test",
                        item_id="cmd-child",
                        started_at=now - 10,
                    ),
                ),
            ),
        },
    )
    assert write_harness_background_sync(
        event_bus,
        "runner-other",
        {
            parent: AgentHarnessBackground(
                harness="codex",
                items=(BackgroundItem(BackgroundKind.COMMAND, "stale command"),),
            )
        },
    )
    return parent, hidden_child


def _assert_merged_shells_and_workers(live: AgentInspectLive, hidden_child: int) -> None:
    assert len(live.background_work.tasks) == 2
    platform_task, harness_task = live.background_work.tasks
    assert (platform_task.source, platform_task.task_id, platform_task.inspectable) == (
        "platform",
        "shell:7",
        True,
    )
    assert (
        harness_task.source,
        harness_task.task_id,
        harness_task.harness,
        harness_task.label,
        harness_task.inspectable,
        harness_task.shell_session_id,
    ) == ("harness", "harness:task-7128", Harness.ANTIGRAVITY, "pnpm test --watch", False, None)
    assert harness_task.started_at is not None

    assert len(live.background_work.meiva_workers) == 2
    by_source = {w.source: w for w in live.background_work.meiva_workers}
    assert (by_source["platform"].id, by_source["platform"].active_shells_count) == (
        hidden_child,
        1,
    )
    assert (
        by_source["harness"].id,
        by_source["harness"].external_id,
        by_source["harness"].label,
        by_source["harness"].harness,
        by_source["harness"].status,
        by_source["harness"].active_workers_count,
    ) == (None, "conv-abc", "Codebase Researcher", Harness.ANTIGRAVITY, "running", 2)
    assert by_source["harness"].started_at is not None


def _assert_merged_schedules(live: AgentInspectLive, parent: int) -> None:
    assert len(live.schedules) == 3
    assert [s.name for s in live.schedules if s.source == "platform"] == ["db-sched"]
    harness_scheds = [s for s in live.schedules if s.source == "harness"]
    assert {s.name for s in harness_scheds} == {
        "Poll CI in 5m",
        "recurring cron `*/10 * * * *`: check deploy",
    }
    for sched in harness_scheds:
        assert (sched.id, sched.owner_agent_id, sched.status) == (None, parent, "scheduled")
        assert sched.next_launch_at is not None


def test_harness_background_work_merges_into_inspector_and_sidebar_counts(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    parent, hidden_child = _seed_harness_background_fixture(db_conn, event_bus)
    probe = completed({"shells": [{"id": 7, "name": "dev-pty", "uptime_seconds": 6}]})
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": probe}),
        gateway_test_client() as client,
    ):
        roster = client.get("/api/agents/roster")
        assert roster.status_code == 200, roster.text
        parent_card = {row["agent_id"]: row for row in roster.json()["agents"]}[parent]
        expected_counts = (2, 2, 3)
        assert (
            parent_card["active_shells_count"],
            parent_card["active_workers_count"],
            parent_card["active_schedules_count"],
        ) == expected_counts

        (dir_card,) = client.get("/api/agents", params={"limit": 1, "query": f"#{parent}"}).json()[
            "agents"
        ]
        assert (
            dir_card["active_shells_count"],
            dir_card["active_workers_count"],
            dir_card["active_schedules_count"],
        ) == expected_counts

        live_resp = client.get(f"/api/agents/{parent}/inspect/live")
        assert live_resp.status_code == 200, live_resp.text
        live = AgentInspectLive.model_validate_json(live_resp.content)
        _assert_merged_shells_and_workers(live, hidden_child)
        _assert_merged_schedules(live, parent)
        assert (
            client.get(
                f"/api/agents/{parent}/inspect/background-tasks/harness:task-7128"
            ).status_code
            == 422
        )
