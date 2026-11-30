from collections.abc import Iterator
from pathlib import Path
from typing import Literal, cast

import psycopg
import pytest

from base.api_contracts.agent_contract import Harness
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
