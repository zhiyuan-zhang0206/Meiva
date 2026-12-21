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
    get_when,
    legacy_alias_entries,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
)
from .node_user_fixture import configure_user_relay

_LIVE_AGENTS = "/api/chat/live/agents"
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


def _add_migrated_worker(
    config: Path, *, node: str, agent: UUID = OTHER_AGENT, parent_alias: int = 42
) -> None:
    workspace = config.parent / str(agent)
    workspace.mkdir()
    value = read_node_document(config.parent, config)
    entries = _ROWS.validate_python(value["agents"])
    value["agents"] = [
        *entries,
        {
            "agent": str(agent),
            "host_node": node,
            "activate": True,
            "workspace": str(workspace),
            "directory_facts": {
                "spawner": f"agent:{parent_alias}",
                "display_to_user": False,
                "label": "Migrated checks",
                "last_active_at": _DUE.isoformat(),
            },
        },
    ]
    aliases = ((42, AGENT), (43, OTHER_AGENT), (44, _GRANDCHILD))
    value["legacy_aliases"] = legacy_alias_entries(aliases)
    save_node_config(config.parent, config, value)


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
    _add_migrated_worker({"mini": host, "air": ingress}[worker_node], node=worker_node)
    if worker_node == "mini":
        _add_migrated_worker(ingress, node="air", agent=_GRANDCHILD, parent_alias=43)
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
        available = await get_when(
            client,
            _LIVE_AGENTS,
            lambda response: (
                response.status_code == 200
                and bool(_VALUES.validate_json(response.content)["agents"])
            ),
        )
        payload = _VALUES.validate_json(available.content)
        assert payload["unavailable_hosts"] == []
        (old_row,) = _ROWS.validate_python(payload["agents"])
        await _assert_parent_schedule(client, target, old_row)
        await _assert_worker_schedule(client, source, worker_node)


def _without_liveness_diff(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    ignored = {"active_schedules", "active", "liveness"}
    return {key: value for key, value in row.items() if key not in ignored}


async def _assert_parent_schedule(
    client: httpx.AsyncClient, target: Path, old_row: dict[str, JsonValue]
) -> None:
    assert (
        old_row["agent"],
        old_row["alias"],
        old_row["active_workers_count"],
        old_row["active_descendants_count"],
        old_row["active_hidden_descendants_count"],
        old_row["working"],
        old_row["active"],
        old_row["liveness"],
    ) == (str(AGENT), "42", 0, 0, 0, False, False, "idle")
    assert "subagents" not in old_row
    assert "active_schedules" not in old_row
    assert "host_model" not in old_row

    database = target / "state" / "agents" / str(AGENT) / "agent.db"
    _seed_rows(database, alias=42)

    response = await client.get(_LIVE_AGENTS)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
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
    response = await client.get(_LIVE_AGENTS)
    assert response.status_code == 200
    (worker_row,) = _ROWS.validate_python(_VALUES.validate_json(response.content)["agents"])
    expected_count = 2 if nested else 1
    assert worker_row["active_workers_count"] == expected_count
    assert worker_row["active_descendants_count"] == expected_count
    assert worker_row["active_hidden_descendants_count"] == expected_count
    assert worker_row["active"] is True
    assert worker_row["working"] is False
    assert worker_row["liveness"] == "active"
    assert worker_row["subagents"] == [
        {
            "active": True,
            "active_descendants_count": 1 if nested else 0,
            "active_hidden_descendants_count": 1 if nested else 0,
            "active_shells_count": 0,
            "active_schedules_count": 0 if nested else 1,
            "active_workers_count": 1 if nested else 0,
            "agent": str(OTHER_AGENT),
            "alias": "43",
            "display_to_user": False,
            "external_id": None,
            "harness": "claude_code",
            "has_live_background": False,
            "has_live_schedule": not nested,
            "label": "Migrated checks",
            "last_active_at": "2099-12-13T17:00:00Z",
            "liveness": "active",
            "model": None,
            "node": worker_node,
            "source": "platform",
            "started_at": None,
            "status": "idling",
            "working": False,
        }
    ]
