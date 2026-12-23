import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

from .node_fixture import (
    HOST_TOKEN,
    agent_list_when,
    learn_aliases,
    read_agent_list,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
)
from .node_user_fixture import configure_user_relay

_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_VALUES = TypeAdapter(dict[str, JsonValue])
_GRANDCHILD = UUID("0190a000-0000-7000-8000-000000000003")
_DUE = datetime(2099, 12, 13, 17, 0, tzinfo=UTC)


def _seed_rows(database: Path, *, alias: int, machine: str = "mini") -> None:
    del alias, machine
    # An enabled `at` schedule, a stopped one and a fired one (an `at` stops after it fires).
    definitions: tuple[tuple[int, bool], ...] = ((17, True), (18, False), (20, False))
    trigger = ScheduleTrigger(kind="at", timezone="UTC", run_at=_DUE)
    with AGENT_DB.write(database, darwin=False, timeout_s=3) as conn:
        for schedule_id, enabled in definitions:
            _ = insert_schedule(
                conn,
                NewSchedule(
                    name=f"Planning {schedule_id}",
                    description="PRIVATE_DESCRIPTION",
                    trigger=trigger,
                    action="message",
                    timeout_seconds=30,
                    next_fire_at=_DUE if enabled else None,
                    created_by=None,
                    target_agent_uuid=str(AGENT),
                    message="PRIVATE_WAKE_TEXT",
                ),
                now=_DUE,
                schedule_id=schedule_id,
            )


def _add_hidden_worker(
    config: Path, *, node: str, agent: UUID = OTHER_AGENT, parent: UUID = AGENT
) -> None:
    workspace = config.parent / str(agent)
    workspace.mkdir()
    value = read_node_document(config.parent, config)
    entries = _ROWS.validate_python(value["agents"])
    value["agents"] = [
        *entries,
        {
            "agent": str(agent),
            "activate": True,
            "workspace": str(workspace),
            "parent": str(parent),
            "display_to_user": False,
            "label": "Hidden checks",
        },
    ]
    save_node_config(config.parent, config, value)
    learn_aliases(config.parent, {AGENT: 42, OTHER_AGENT: 43, _GRANDCHILD: 44})


@pytest.mark.parametrize("worker_node", ["mini", "air"])
async def test_live_roster_shows_current_agent_schedule_metadata(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], worker_node: str
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    ingress_port, host_port, ingress_peer, host_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    ingress, host = configure_user_relay(
        source,
        target,
        ingress_port,
        host_port,
        ingress_peer,
        host_peer,
        host_peer,
    )
    _add_hidden_worker({"mini": host, "air": ingress}[worker_node], node=worker_node)
    if worker_node == "mini":
        _add_hidden_worker(ingress, node="air", agent=_GRANDCHILD, parent=OTHER_AGENT)
    async with (
        serve_fixture(
            source, "ingress.log", partial(start_host, source, ingress, browser_port=gateway_port)
        ),
        serve_fixture(target, "host.log", partial(start_host, target, host)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
        ) as client,
    ):
        available = await agent_list_when(
            client,
            lambda response: (
                response.status_code == 200
                and bool(_VALUES.validate_json(response.content)["agents"])
            ),
            hosts=2,
        )
        payload = _VALUES.validate_json(available.content)
        assert payload["unavailable_hosts"] == []
        (old_row,) = _ROWS.validate_python(payload["agents"])
        await _assert_parent_schedule(client, target, old_row)
        await _assert_worker_schedule(client, source, worker_node)


async def _read_afresh(client: httpx.AsyncClient) -> httpx.Response:
    """The list after rows were seeded past the Host, which hears only its own commits: wait out
    the streams the last read left open, so every Host reads again."""
    await asyncio.sleep(4)
    return await read_agent_list(client, hosts=2)


def _without_liveness_diff(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    ignored = {"active_schedules", "active_schedules_count", "active", "liveness"}
    return {key: value for key, value in row.items() if key not in ignored}


async def _assert_parent_schedule(
    client: httpx.AsyncClient, target: Path, old_row: dict[str, JsonValue]
) -> None:
    assert (
        old_row["agent"],
        old_row["alias"],
        old_row["active_descendants_count"],
        old_row["active_hidden_descendants_count"],
        old_row["working"],
        old_row["active"],
        old_row["liveness"],
    ) == (str(AGENT), "42", 0, 0, False, False, "idle")
    assert "descendants" not in old_row
    assert "active_schedules" not in old_row
    assert "host_model" not in old_row

    database = target / "state" / "agents" / str(AGENT) / "agent.db"
    _seed_rows(database, alias=42)

    response = await _read_afresh(client)
    assert response.status_code == 200
    (row,) = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
    assert row["active_schedules"] == [
        {
            "id": 17,
            "external_id": None,
            "source": "platform",
            "name": "Planning 17",
            "status": "scheduled",
            "trigger_kind": "at",
            "cron_expr": None,
            "interval_seconds": None,
            "run_at": "2099-12-13T17:00:00Z",
            "timezone": "UTC",
            "next_launch_at": "2099-12-13T17:00:00Z",
        }
    ]
    assert "PRIVATE_" not in response.text
    assert (row["active"], row["working"], row["liveness"]) == (True, False, "active")
    assert _without_liveness_diff(row) == _without_liveness_diff(old_row)


async def _assert_worker_schedule(
    client: httpx.AsyncClient, source: Path, worker_node: str
) -> None:
    nested = worker_node == "mini"
    scheduled_worker = _GRANDCHILD if nested else OTHER_AGENT
    worker_db = source / "state" / "agents" / str(scheduled_worker) / "agent.db"
    _seed_rows(worker_db, alias=44 if nested else 43, machine="air")
    response = await _read_afresh(client)
    assert response.status_code == 200
    (worker_row,) = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
    expected_count = 2 if nested else 1
    assert worker_row["active_descendants_count"] == expected_count
    assert worker_row["active_hidden_descendants_count"] == expected_count
    assert worker_row["active"] is True
    assert worker_row["working"] is False
    assert worker_row["liveness"] == "active"
    listed = _ROWS.validate_python(worker_row["descendants"])
    below = [(row["agent"], row["parent_id"], row["active_schedules_count"]) for row in listed]
    assert below == (
        [(str(OTHER_AGENT), None, 1), (str(_GRANDCHILD), str(OTHER_AGENT), 1)]
        if nested
        else [(str(OTHER_AGENT), None, 1)]
    )
