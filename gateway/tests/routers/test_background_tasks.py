from collections.abc import Iterator
from pathlib import Path
from typing import Literal, cast

import psycopg
import pytest

from base.api_contracts.agent_contract import Harness
from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import recorded_events
from gateway.inspect.router import subagent_inspection
from gateway.inspect.schemas import (
    AgentInspectLive,
    BackgroundTask,
    BackgroundTaskUnavailable,
    ShellTaskDetail,
    SubagentOutputPage,
    SubagentTaskSnapshot,
)
from gateway.tests.auth.gateway_config import (
    GatewayTestClient,
    anonymous_gateway_client,
    gateway_test_app,
    gateway_test_client,
)
from gateway.tests.support.runner_ops.ops_stub import completed, runner_ops


class FixtureOwner:
    def __init__(self, parent: int, harness: Harness, transcript: Path) -> None:
        self.parent = parent
        self.transcript = transcript
        self.opens = 0
        self.list_timed_out = False
        self.unavailable: Literal["forbidden", "offline"] | None = None
        self.task = BackgroundTask(
            task_id="subagent:fixture",
            kind="subagent",
            harness=harness,
            status="completed",
            label="Index docs",
            inspectable=True,
        )

    async def list_tasks(self, agent_id: int, machine: str) -> SubagentTaskSnapshot:
        assert machine == "runner-a"
        if self.list_timed_out:
            raise TimeoutError
        return SubagentTaskSnapshot(tasks=[self.task] if agent_id == self.parent else [])

    async def read_task(
        self, agent_id: int, machine: str, task_id: str, cursor: str | None
    ) -> SubagentOutputPage | BackgroundTaskUnavailable:
        assert (agent_id, machine, task_id) == (self.parent, "runner-a", self.task.task_id)
        if self.unavailable is not None:
            return BackgroundTaskUnavailable(reason=self.unavailable)
        if not self.transcript.exists():
            return BackgroundTaskUnavailable(reason="expired")
        with self.transcript.open("rb") as stream:
            self.opens += 1
            _ = stream.seek(int(cursor or "0"))
            output = stream.read(64)
            return SubagentOutputPage(
                task=self.task,
                output=output.decode(),
                next_cursor=str(stream.tell()) if len(output) == 64 else None,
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


@pytest.fixture(params=list(Harness))
def fixture_owner(
    db_conn: psycopg.Connection, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[tuple[GatewayTestClient, FixtureOwner, int]]:
    harness = cast(Harness, request.param)
    parent, other = _agent(db_conn, harness), _agent(db_conn, harness)
    path = tmp_path / "child.jsonl"
    _ = path.write_text("x" * 64 + "end")
    owner = FixtureOwner(parent, harness, path)
    app = gateway_test_app()
    app.dependency_overrides[subagent_inspection] = lambda: owner
    probe = completed({"shells": [{"id": 7, "name": "watcher", "uptime_seconds": 6}]})
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": probe}),
        gateway_test_client(app) as client,
    ):
        yield client, owner, other


def test_list_and_switch_open_zero_child_files(
    fixture_owner: tuple[GatewayTestClient, FixtureOwner, int],
) -> None:
    client, owner, other_id = fixture_owner
    base = f"/api/agents/{owner.parent}/inspect"
    response = client.get(f"{base}/live")
    assert response.status_code == 200
    live = AgentInspectLive.model_validate_json(response.content)
    assert live.background_work is not None
    assert [row.kind for row in live.background_work.tasks] == ["shell", "subagent"]
    assert live.background_work.tasks[0].shell_session_id == 7
    assert live.background_work.tasks[1] == owner.task
    assert client.get(f"/api/agents/{other_id}/inspect/live").status_code == 200
    assert owner.opens == 0


@pytest.mark.parametrize("harness", list(Harness))
def test_production_inspector_reports_missing_cli_inventory_as_unsupported(
    db_conn: psycopg.Connection, harness: Harness
) -> None:
    parent = _agent(db_conn, harness)
    with (
        runner_ops(db_conn, "runner-a", {"shell_probe": completed({"shells": []})}),
        gateway_test_client() as client,
    ):
        response = client.get(f"/api/agents/{parent}/inspect/live")

    assert response.status_code == 200, response.text
    work = AgentInspectLive.model_validate_json(response.content).background_work
    assert work is not None
    assert work.shells_available
    assert work.subagents_state == "unsupported"
    assert work.tasks == []
    assert work.meiva_workers == []


def test_cli_inventory_timeout_preserves_shells(
    fixture_owner: tuple[GatewayTestClient, FixtureOwner, int],
) -> None:
    client, owner, _ = fixture_owner
    owner.list_timed_out = True
    response = client.get(f"/api/agents/{owner.parent}/inspect/live")

    assert response.status_code == 200, response.text
    work = AgentInspectLive.model_validate_json(response.content).background_work
    assert work is not None
    assert work.subagents_state == "offline"
    assert work.shells_available
    assert [task.task_id for task in work.tasks] == ["shell:7"]
    assert owner.opens == 0


def test_detail_reads_one_bounded_page_per_request(
    fixture_owner: tuple[GatewayTestClient, FixtureOwner, int],
) -> None:
    client, owner, _ = fixture_owner
    base = f"/api/agents/{owner.parent}/inspect"
    route = f"{base}/background-tasks/subagent:fixture"
    response = client.get(route)
    assert response.headers["cache-control"] == "no-store"
    first = SubagentOutputPage.model_validate_json(response.content)
    assert first.output == "x" * 64
    assert owner.opens == 1
    response = client.get(route, params={"cursor": first.next_cursor})
    last = SubagentOutputPage.model_validate_json(response.content)
    assert last.output == "end"
    assert last.next_cursor is None
    assert client.get(f"{base}/live").status_code == 200
    assert owner.opens == 2

    owner.transcript.unlink()
    expired = BackgroundTaskUnavailable.model_validate_json(client.get(route).content)
    assert expired.reason == "expired"
    assert owner.opens == 2


def test_detail_requires_task_membership_and_rejects_path_tokens(
    fixture_owner: tuple[GatewayTestClient, FixtureOwner, int],
) -> None:
    client, owner, other = fixture_owner
    path = "inspect/background-tasks"
    route = f"/api/agents/{owner.parent}/{path}"
    assert client.get(f"/api/agents/{other}/{path}/subagent:fixture").status_code == 404
    shell = ShellTaskDetail.model_validate_json(client.get(f"{route}/shell:7").content)
    assert shell.shell_session_id == 7
    assert client.get(f"{route}/shell:8").status_code == 404
    assert client.get(f"{route}/subagent:%2e%2e%5cchild.jsonl").status_code == 422
    assert client.get(f"{route}/subagent:fixture", params={"cursor": "../child"}).status_code == 422
    assert owner.opens == 0


@pytest.mark.parametrize("reason", ["forbidden", "offline"])
def test_owner_availability_prevents_output_open(
    fixture_owner: tuple[GatewayTestClient, FixtureOwner, int],
    reason: Literal["forbidden", "offline"],
) -> None:
    client, owner, _ = fixture_owner
    owner.unavailable = reason
    route = f"/api/agents/{owner.parent}/inspect/background-tasks/subagent:fixture"
    result = BackgroundTaskUnavailable.model_validate_json(client.get(route).content)
    assert result.reason == reason
    assert owner.opens == 0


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
    idle: list[int],
    shelled: int,
    relay: int,
) -> None:
    response = client.get(f"/api/agents/{parent}/inspect/live")
    assert response.status_code == 200, response.text
    live = AgentInspectLive.model_validate_json(response.content)
    assert live.background_work is not None
    assert live.background_work.subagents_state == "unsupported"
    workers = live.background_work.meiva_workers
    assert {worker.id for worker in workers[: len(active)]} == active
    assert [(worker.id, worker.status) for worker in workers[len(active) :]] == [
        (worker_id, "idling") for worker_id in idle
    ]
    assert {worker.id: worker.active_workers_count for worker in workers}[relay] == 1
    assert {worker.id: worker.active_shells_count for worker in workers}[shelled] == 2


def test_directory_and_inspector_batch_workers_across_visibility(
    db_conn: psycopg.Connection,
) -> None:
    parent, running, shelled, idle, relay, leaf, visible, ended = [
        _agent(db_conn, Harness.MEIVA) for _ in range(8)
    ]
    try:
        _ = db_conn.execute(
            "ALTER TABLE agents_meta ADD COLUMN display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET spawner = %s WHERE id = ANY(%s)",
            (f"agent:{parent}", [running, shelled, idle, relay, visible, ended]),
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET spawner = %s WHERE id = %s", (f"agent:{relay}", leaf)
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET display_to_user = FALSE WHERE id = ANY(%s)",
            ([running, shelled, idle, relay, leaf, ended],),
        )
        _ = db_conn.execute(
            "UPDATE agents_meta SET status = 'running' WHERE id = ANY(%s)",
            ([running, leaf, visible],),
        )
        _ = db_conn.execute("UPDATE agents_meta SET status = 'terminated' WHERE id = %s", (ended,))
        _ = db_conn.execute(
            "INSERT INTO schedules (name, script, command, machine, owner_agent_id, "
            "trigger_kind, interval_seconds, enabled) "
            "VALUES ('enabled', '', 'pass', 'runner-a', %s, 'every', 60, TRUE), "
            "('disabled', '', 'pass', 'runner-a', %s, 'every', 60, FALSE)",
            (parent, parent),
        )
        db_conn.commit()
        shell_counts = completed(
            {"machine": "runner-a", "counts": {str(parent): 1, str(shelled): 2}}
        )
        with (
            runner_ops(
                db_conn,
                "runner-a",
                {"shell_counts": shell_counts, "shell_probe": completed({"shells": []})},
            ) as runner,
            gateway_test_client() as client,
        ):
            page = client.get("/api/agents", params={"limit": 1, "query": f"#{parent}"})
            assert page.status_code == 200, page.text
            assert len(runner.calls_of("shell_counts")) == 1
            (card,) = page.json()["agents"]
            assert (
                card["active_schedules_count"],
                card["active_shells_count"],
                card["active_workers_count"],
            ) == (1, 1, 4)
            roster = client.get("/api/agents/roster")
            assert roster.status_code == 200, roster.text
            assert {row["agent_id"]: row for row in roster.json()["agents"]}[parent][
                "active_workers_count"
            ] == 4
            _assert_inspector_workers(
                client,
                parent,
                active={running, shelled, relay, visible},
                idle=[ended, idle],
                shelled=shelled,
                relay=relay,
            )
            assert len(runner.calls_of("shell_counts")) == 3
            assert runner.payloads("shell_probe") == [{"agent_id": parent}]

            _ = db_conn.execute("ALTER TABLE agents_meta DROP COLUMN display_to_user")
            db_conn.commit()
            old = client.get("/api/agents", params={"query": f"#{parent}"}).json()["agents"][0]
            assert old["active_workers_count"] == 4
            assert old["active_schedules_count"] == old["active_shells_count"] == 1
            _assert_inspector_workers(
                client,
                parent,
                active={running, shelled, relay, visible},
                idle=[ended, idle],
                shelled=shelled,
                relay=relay,
            )
    finally:
        db_conn.rollback()
        _ = db_conn.execute("ALTER TABLE agents_meta DROP COLUMN IF EXISTS display_to_user")
        db_conn.commit()


def test_visibility_patch_broadcasts_changes_and_rejects_coercion(
    db_conn: psycopg.Connection, event_bus: EventBus
) -> None:
    target = _agent(db_conn, Harness.MEIVA)
    path = f"/api/agents/{target}/visibility"
    with gateway_test_client() as client:
        old = client.patch(path, json={"display_to_user": False})
        assert old.json() == {"display_to_user": True, "supported": False}
        assert client.patch(path, json={"display_to_user": "false"}).status_code == 422
        assert client.patch(path, json={"display_to_user": 1}).status_code == 422
        assert (
            client.patch(
                f"/api/agents/{target + 1}/visibility", json={"display_to_user": True}
            ).status_code
            == 404
        )

        try:
            _ = db_conn.execute(
                "ALTER TABLE agents_meta ADD COLUMN display_to_user BOOLEAN NOT NULL DEFAULT TRUE"
            )
            db_conn.commit()
            with recorded_events(event_bus) as received:
                for visible in (False, False, True):
                    response = client.patch(path, json={"display_to_user": visible})
                    assert response.json() == {"display_to_user": visible, "supported": True}
                    assert db_conn.execute(
                        "SELECT display_to_user FROM agents_meta WHERE id = %s", (target,)
                    ).fetchone() == (visible,)
            assert [
                event["agent_id"] for event in received if event["role"] == "agent_updated"
            ] == [target, target]
        finally:
            db_conn.rollback()
            _ = db_conn.execute("ALTER TABLE agents_meta DROP COLUMN IF EXISTS display_to_user")
            db_conn.commit()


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
