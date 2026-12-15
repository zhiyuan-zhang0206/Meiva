import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.web.schedules import ScheduleLogsView
from base.cluster.authority.peer_contract.tests.signing import AGENT, CLUSTER, KEYS
from base.daemon.schedules.owner_definition import (
    OwnerScheduleDefinition,
    import_owner_schedule,
    install_owner_schedule_schema,
)
from base.daemon.schedules.owner_read import ScheduleReadSeed, seed_owner_schedule_reads
from base.daemon.schedules.sqlite_store import MachineScheduleScope, install_occurrence_schema
from base.db.sqlite.write import write_transaction
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    configure_node,
    get_when,
    serve_fixture,
    start_gateway,
    start_owner,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db import (
    ExternalScheduleStore,
    ensure_host_db,
    host_db_connection,
)

_PARAMETERS: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])


def _seed_machine_schedule(
    home: Path,
    node: str,
    *,
    schedule_id: int,
    name: str,
    script: str,
    now: datetime,
) -> str:
    defn = OwnerScheduleDefinition(
        schedule_id=schedule_id,
        trigger_kind="cron",
        script=script,
        timeout_seconds=30,
        next_launch_at=datetime(2099, 1, 1, 12, 0, tzinfo=UTC),
        enabled=True,
        run_at=None,
        cron_expr="0 12 * * *",
        interval_seconds=None,
        timezone="UTC",
        secret_env_vars=(),
    )
    seed = ScheduleReadSeed(
        id=schedule_id,
        name=name,
        description=f"{node} machine job",
        enabled=True,
        status="scheduled",
        last_error=None,
        created_at=now - timedelta(days=1),
        updated_at=now - timedelta(hours=1),
        created_by_agent_id=None,
        next_launch_at=defn.next_launch_at,
    )
    node_db = home / "state" / "host.db"
    node_db.parent.mkdir(parents=True, exist_ok=True)
    with write_transaction(node_db, darwin=False, timeout_s=3.0) as conn:
        MachineScheduleScope(CLUSTER, node).bind(conn)
        install_owner_schedule_schema(conn)
        install_occurrence_schema(conn)
        import_owner_schedule(conn, defn)
        seed_owner_schedule_reads(
            conn, machine=node, owner_agent_id=None, generation=0, rows=(seed,)
        )
    return defn.approval_digest


def _owner_profile(
    home: Path,
    node: str,
    owner_port: int,
    peer_port: int,
    endpoints: dict[str, str],
    *,
    with_agent: bool,
    now: datetime,
) -> Path:
    config = configure_node(home, owner_port)
    data = _PARAMETERS.validate_json(config.read_bytes())
    data["node"] = node
    if not with_agent:
        data["agents"] = []
    key = home / "node-signing-key"
    _ = key.write_text(KEYS[node].private_bytes_raw().hex())
    key.chmod(0o600)
    token_file = home / "cluster-token"
    _ = token_file.write_text("cluster-peer-token-fixture-0123456789abcdef")
    token_file.chmod(0o600)
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "node_key_file": str(key),
        "cluster_token_file": str(token_file),
        "endpoints": dict[str, JsonValue](endpoints),
    }
    machine_ws = home / "machine-workspace"
    machine_ws.mkdir()
    digest = _seed_machine_schedule(
        home,
        node,
        schedule_id=1,
        name=f"{node}-machine-job",
        script=f"print('{node}-schedule-ran-ok')",
        now=now,
    )
    data["machine_schedules"] = {
        "workspace": str(machine_ws),
        "node_key_file": str(key),
        "script_digests": {"1": digest},
    }
    _ = config.write_bytes(_PARAMETERS.dump_json(data))
    return config


async def _assert_stop_disambiguation(client: httpx.AsyncClient, route: str) -> None:
    stop_res = await client.post(f"{route}/stop", json={"host": "air", "scope": "machine", "id": 1})
    assert stop_res.status_code == 200
    assert _PARAMETERS.validate_json(stop_res.content)["enabled"] is False
    mini_item = await client.get(
        f"{route}/item", params={"host": "mini", "scope": "machine", "id": 1}
    )
    assert mini_item.status_code == 200
    assert _PARAMETERS.validate_json(mini_item.content)["enabled"] is True


async def _assert_run_now_and_logs(client: httpx.AsyncClient, route: str) -> None:
    run_res = await client.post(
        f"{route}/run-now", json={"host": "mini", "scope": "machine", "id": 1}
    )
    assert run_res.status_code == 200
    runs_res = await get_when(
        client,
        f"{route}/runs?host=mini&scope=machine&id=1",
        lambda r: (
            r.status_code == 200
            and any(row["ok"] is True for row in _ROWS.validate_json(r.content))
        ),
    )
    assert runs_res.status_code == 200
    logs_res = await client.get(
        f"{route}/logs", params={"host": "mini", "scope": "machine", "id": 1}
    )
    assert logs_res.status_code == 200
    logs_view = ScheduleLogsView.model_validate_json(logs_res.content)
    assert logs_view.source == "latest"
    assert any("mini-schedule-ran-ok" in line for line in logs_view.lines)


async def _assert_delete_rules(client: httpx.AsyncClient, route: str) -> None:
    del_managed = await client.post(
        f"{route}/delete", json={"host": "mini", "scope": "machine", "id": 1}
    )
    assert del_managed.status_code == 409
    del_ext = await client.post(
        f"{route}/delete", json={"host": "mini", "scope": "external", "id": 1}
    )
    assert del_ext.status_code == 200


class _PortBindConflictError(RuntimeError):
    pass


async def _wait_processes_and_get(
    client: httpx.AsyncClient,
    path: str,
    ready: Callable[[httpx.Response], bool],
    watched: tuple[tuple[asyncio.subprocess.Process, Path], ...],
) -> httpx.Response:
    async with asyncio.timeout(15):
        while True:
            for proc, log_path in watched:
                if proc.returncode is not None:
                    log_text = log_path.read_text(encoding="utf-8", errors="replace")
                    if "address already in use" in log_text.lower():
                        raise _PortBindConflictError(log_text[-2000:])
                    raise RuntimeError(
                        f"fixture process exited ({proc.returncode}): {log_text[-2000:]}"
                    )
            with suppress(httpx.ConnectError):
                response = await client.get(path)
                if ready(response):
                    return response
            await asyncio.sleep(0.05)


async def _run_node_schedules_scenario(
    run_dir: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime.now(UTC)
    mini, air = run_dir / "mini", run_dir / "air"
    mini.mkdir(parents=True)
    air.mkdir()
    mini_port, mini_peer, air_port, air_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    mini_cfg = _owner_profile(
        mini,
        "mini",
        mini_port,
        mini_peer,
        {"air": f"http://127.0.0.1:{air_peer}"},
        with_agent=True,
        now=now,
    )
    air_cfg = _owner_profile(
        air,
        "air",
        air_port,
        air_peer,
        {"mini": f"http://127.0.0.1:{mini_peer}"},
        with_agent=False,
        now=now,
    )
    host_db = ensure_host_db(mini / "state", darwin=False)
    with host_db_connection(host_db, darwin=False) as conn:
        _ = ExternalScheduleStore().create_schedule(
            conn,
            name="mini-external-job",
            description="ext",
            trigger_kind="every",
            target_agent_uuid=str(AGENT),
            target_alias=None,
            message="wake",
            interval_seconds=120,
            machine="mini",
            now=now,
        )

    route = "/api/node/schedules"
    async with AsyncExitStack() as stack:
        mini_proc = await stack.enter_async_context(
            serve_fixture(mini, "owner.log", partial(start_owner, mini, mini_cfg))
        )
        gw_proc = await stack.enter_async_context(
            serve_fixture(
                mini, "gateway.log", partial(start_gateway, mini, gateway_port, mini_port)
            )
        )
        air_stack = await stack.enter_async_context(AsyncExitStack())
        air_proc = await air_stack.enter_async_context(
            serve_fixture(air, "owner.log", partial(start_owner, air, air_cfg))
        )
        client = await stack.enter_async_context(
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False)
        )
        watched = (
            (mini_proc, mini / "owner.log"),
            (gw_proc, mini / "gateway.log"),
            (air_proc, air / "owner.log"),
        )
        _ = await _wait_processes_and_get(client, route, lambda r: r.status_code == 401, watched)
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        res = await _wait_processes_and_get(
            client,
            route,
            lambda r: (
                r.status_code == 200
                and len(_ROWS.validate_python(_PARAMETERS.validate_json(r.content)["schedules"]))
                == 3
            ),
            watched,
        )
        payload = _PARAMETERS.validate_json(res.content)
        assert payload["unavailable_nodes"] == ["laptop-air"]
        rows = _ROWS.validate_python(payload["schedules"])
        assert [(r["host"], r["scope"], r["id"], r["name"], r["managed"]) for r in rows] == [
            ("air", "machine", 1, "air-machine-job", True),
            ("mini", "external", 1, "mini-external-job", False),
            ("mini", "machine", 1, "mini-machine-job", True),
        ]
        assert len({str(r["schedule_key"]) for r in rows}) == 3

        await _assert_stop_disambiguation(client, route)
        await _assert_run_now_and_logs(client, route)
        await _assert_delete_rules(client, route)

        await air_stack.aclose()
        degraded = await client.get(route)
        assert degraded.status_code == 200
        degraded_payload = _PARAMETERS.validate_json(degraded.content)
        assert degraded_payload["unavailable_nodes"] == ["air", "laptop-air"]


async def test_node_schedules_api_aggregates_peers_disambiguates_ids_and_controls(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    root = tmp_path.resolve()
    for attempt in range(3):
        try:
            await _run_node_schedules_scenario(root / f"attempt-{attempt}", unused_tcp_port_factory)
            return
        except _PortBindConflictError:
            if attempt == 2:
                raise
