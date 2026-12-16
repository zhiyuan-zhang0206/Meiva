from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT, signed_link
from base.cluster.authority.peer_contract.trust import OPERATOR
from base.daemon.schedules.host_definition import (
    HostScheduleDefinition,
    ScheduleWake,
    import_host_schedule,
    install_host_schedule_schema,
)
from base.daemon.schedules.host_read import (
    ScheduleReadSeed,
    ScheduleStatus,
    seed_host_schedule_reads,
)
from base.db.sqlite.write import write_transaction

from .node_fixture import (
    GATEWAY_TOKEN,
    get_when,
    serve_fixture,
    signed_aliases,
    start_gateway,
    start_host,
)
from .node_operator_fixture import configure_operator_relay

_LIVE_AGENTS = "/api/node/chat/live/agents"
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_VALUES = TypeAdapter(dict[str, JsonValue])
_GRANDCHILD = UUID("0190a000-0000-7000-8000-000000000003")
_DUE = datetime(2099, 12, 13, 17, 0, tzinfo=UTC)


def _seed_rows(database: Path, *, alias: int, machine: str = "mini") -> None:
    definitions: tuple[tuple[int, bool, ScheduleStatus], ...] = (
        (17, True, "scheduled"),
        (18, False, "stopped"),
        (19, True, "cancelled"),
        (20, True, "completed"),
    )
    rows: list[ScheduleReadSeed] = []
    with write_transaction(database, darwin=False, timeout_s=3) as conn:
        install_host_schedule_schema(conn)
        for schedule_id, enabled, status in definitions:
            next_launch = _DUE if enabled else None
            import_host_schedule(
                conn,
                HostScheduleDefinition(
                    schedule_id=schedule_id,
                    trigger_kind="at",
                    script="raise AssertionError('PRIVATE_SCRIPT')",
                    enabled=enabled,
                    next_launch_at=next_launch,
                    run_at=_DUE,
                    timeout_seconds=30,
                    timezone="UTC",
                    cron_expr=None,
                    interval_seconds=None,
                    secret_env_vars=("PRIVATE_SECRET_NAME",),
                    wake=ScheduleWake(agent=AGENT, content="PRIVATE_WAKE_TEXT"),
                ),
            )
            rows.append(
                ScheduleReadSeed(
                    id=schedule_id,
                    name=f"Planning {schedule_id}",
                    description="PRIVATE_DESCRIPTION",
                    enabled=enabled,
                    status=status,
                    last_error=None,
                    created_at=_DUE,
                    updated_at=_DUE,
                    created_by_agent_id=None,
                    next_launch_at=next_launch,
                )
            )
        seed_host_schedule_reads(
            conn, machine=machine, host_agent_id=alias, generation=0, rows=tuple(rows)
        )


def _add_migrated_worker(
    config: Path, *, node: str, agent: UUID = OTHER_AGENT, parent_alias: int = 42
) -> None:
    workspace = config.parent / str(agent)
    workspace.mkdir()
    origin = signed_link(
        index=0,
        host=node,
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=agent,
    )
    value = _VALUES.validate_json(config.read_bytes())
    entries = _ROWS.validate_python(value["agents"])
    value["agents"] = [
        *entries,
        {
            "agent": str(agent),
            "activate": True,
            "workspace": str(workspace),
            "placement": [
                {"payload": origin.signing_bytes().decode(), "signature": origin.signature.hex()}
            ],
            "directory_facts": {
                "spawner": f"agent:{parent_alias}",
                "display_to_user": False,
                "label": "Migrated checks",
                "last_active_at": _DUE.isoformat(),
            },
        },
    ]
    aliases = ((42, AGENT), (43, OTHER_AGENT), (44, _GRANDCHILD))
    value["legacy_aliases"] = _VALUES.validate_python(signed_aliases(aliases))
    _ = config.write_bytes(_VALUES.dump_json(value))


@pytest.mark.parametrize("worker_node", ["mini", "air"])
async def test_signed_live_roster_shows_current_agent_schedule_metadata(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], worker_node: str
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    ingress_port, owner_port, ingress_peer, owner_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    ingress, owner = configure_operator_relay(
        source,
        target,
        ingress_port,
        owner_port,
        ingress_peer,
        owner_peer,
        owner_peer,
        actions=["timeline"],
    )
    _add_migrated_worker({"mini": owner, "air": ingress}[worker_node], node=worker_node)
    if worker_node == "mini":
        _add_migrated_worker(ingress, node="air", agent=_GRANDCHILD, parent_alias=43)
    async with (
        serve_fixture(source, "ingress.log", partial(start_host, source, ingress)),
        serve_fixture(target, "owner.log", partial(start_host, target, owner)),
        serve_fixture(
            source, "gateway.log", partial(start_gateway, source, gateway_port, ingress_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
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
        assert set(payload) == {"agents"}
        (old_row,) = _ROWS.validate_python(payload["agents"])
        await _assert_parent_schedule(client, target, old_row)
        await _assert_worker_schedule(client, source, worker_node)


async def _assert_parent_schedule(
    client: httpx.AsyncClient, target: Path, old_row: dict[str, JsonValue]
) -> None:
    assert old_row["agent"] == str(AGENT)
    assert old_row["alias"] == "42"
    assert old_row["active_workers_count"] == 0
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
    assert {key: value for key, value in row.items() if key != "active_schedules"} == old_row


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
    assert worker_row["active_workers_count"] == 1
    assert worker_row["subagents"] == [
        {
            "active_shells_count": 0,
            "active_schedules_count": 0 if nested else 1,
            "active_workers_count": 1 if nested else 0,
            "agent": str(OTHER_AGENT),
            "alias": "43",
            "display_to_user": False,
            "external_id": None,
            "harness": "claude_code",
            "label": "Migrated checks",
            "last_active_at": "2099-12-13T17:00:00Z",
            "model": None,
            "node": worker_node,
            "source": "platform",
            "started_at": None,
            "status": "idling",
        }
    ]
