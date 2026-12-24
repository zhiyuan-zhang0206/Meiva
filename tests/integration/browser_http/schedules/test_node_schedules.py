import asyncio
import os
import signal
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import httpx
import psutil
from pydantic import JsonValue, TypeAdapter

from base.native_process.ownership import OwnedProcess
from meiva_meta_harness.agent_host.daemon.schedules.builtin_schedules import load_manifest
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    ScheduleLogsView,
    ScheduleRunView,
    schedule_key,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
    user_cli,
    write_user_cli_home,
)

_PARAMETERS: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])
_MESSAGE = "Look at the queue"
_BUILTINS = frozenset(builtin.name for builtin in load_manifest())


def _seed_machine_schedule(
    home: Path,
    node: str,
    *,
    name: str,
    script: str,
    now: datetime,
) -> None:
    trigger = ScheduleTrigger(kind="cron", timezone="UTC", cron_expr="0 12 * * *")
    host_db = ensure_host_db(home / "state", darwin=False)
    with HOST_DB.write(host_db, darwin=False, timeout_s=5.0) as conn:
        _ = insert_schedule(
            conn,
            NewSchedule(
                name=name,
                description=f"{node} machine job",
                trigger=trigger,
                action="script",
                timeout_seconds=30,
                next_fire_at=datetime(2099, 1, 1, 12, 0, tzinfo=UTC),
                created_by=None,
                script_text=script,
            ),
            now=now,
            created_at=now - timedelta(days=1),
        )


def _seed_agent_schedule(home: Path, *, schedule_id: int) -> None:
    due = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
    database = home / "state" / "agents" / str(AGENT) / "agent.db"
    with AGENT_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        _ = insert_schedule(
            conn,
            NewSchedule(
                name="reminder",
                description="",
                trigger=ScheduleTrigger(kind="at", timezone="UTC", run_at=due),
                action="message",
                timeout_seconds=30,
                next_fire_at=due,
                created_by=None,
                target_agent_uuid=str(AGENT),
                message=_MESSAGE,
            ),
            now=datetime.now(UTC),
            schedule_id=schedule_id,
        )


def _host_profile(
    home: Path,
    node: str,
    host_port: int,
    peer_port: int,
    endpoints: dict[str, str],
    *,
    with_agent: bool,
    now: datetime,
) -> Path:
    config = configure_node(home, host_port)
    data = read_node_document(home, config)
    data["node"] = node
    if not with_agent:
        data["agents"] = []
    data["peer"] = {
        "host": "127.0.0.1",
        "port": peer_port,
        "endpoints": dict[str, JsonValue](endpoints),
    }
    _seed_machine_schedule(
        home,
        node,
        name=f"{node}-machine-job",
        script=f"print('{node}-schedule-ran-ok')",
        now=now,
    )
    save_node_config(home, config, data)
    return config


async def _assert_stop_disambiguation(client: httpx.AsyncClient, route: str) -> None:
    stop_res = await client.post(f"{route}/stop", json={"host": "air", "scope": "machine", "id": 1})
    assert stop_res.status_code == 200, stop_res.text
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


async def _assert_delete_and_unknown_scope(client: httpx.AsyncClient, route: str) -> None:
    del_ext = await client.post(
        f"{route}/delete", json={"host": "mini", "scope": "external", "id": 1}
    )
    # The retired scope is no longer part of the contract.
    assert del_ext.status_code == 422
    del_managed = await client.post(
        f"{route}/delete", json={"host": "mini", "scope": "machine", "id": 1}
    )
    assert del_managed.status_code == 200, del_managed.text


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
                    # The host's own records go to its home's `logs/host.jsonl`; the captured
                    # stderr keeps only crash output.
                    host_log = log_path.parent / "logs" / "host.jsonl"
                    log_text = "".join(
                        path.read_text(encoding="utf-8", errors="replace")
                        for path in (log_path, host_log)
                        if path.is_file()
                    )
                    raise RuntimeError(
                        f"fixture process exited ({proc.returncode}): {log_text[-2000:]}"
                    )
            with suppress(httpx.ConnectError):
                response = await client.get(path)
                if ready(response):
                    return response
            await asyncio.sleep(0.05)


async def test_node_schedules_api_aggregates_peers_disambiguates_ids_and_controls(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    now = datetime.now(UTC)
    mini, air = tmp_path.resolve() / "mini", tmp_path.resolve() / "air"
    mini.mkdir()
    air.mkdir()
    mini_port, mini_peer, air_port, air_peer, gateway_port = (
        unused_tcp_port_factory() for _ in range(5)
    )
    mini_cfg = _host_profile(
        mini,
        "mini",
        mini_port,
        mini_peer,
        {"air": f"http://127.0.0.1:{air_peer}"},
        with_agent=True,
        now=now,
    )
    air_cfg = _host_profile(
        air,
        "air",
        air_port,
        air_peer,
        {"mini": f"http://127.0.0.1:{mini_peer}"},
        with_agent=False,
        now=now,
    )
    route = "/api/schedules"
    async with AsyncExitStack() as stack:
        mini_proc = await stack.enter_async_context(
            serve_fixture(
                mini, "host.log", partial(start_host, mini, mini_cfg, browser_port=gateway_port)
            )
        )
        air_stack = await stack.enter_async_context(AsyncExitStack())
        air_proc = await air_stack.enter_async_context(
            serve_fixture(air, "host.log", partial(start_host, air, air_cfg))
        )
        client = await stack.enter_async_context(
            httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", trust_env=False)
        )
        watched = (
            (mini_proc, mini / "host.log"),
            (air_proc, air / "host.log"),
        )
        _ = await _wait_processes_and_get(client, route, lambda r: r.status_code == 401, watched)
        client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
        res = await _wait_processes_and_get(
            client,
            route,
            lambda r: (
                r.status_code == 200
                and len(_ROWS.validate_python(_PARAMETERS.validate_json(r.content)["schedules"]))
                == 2 + 2 * len(_BUILTINS)
            ),
            watched,
        )
        payload = _PARAMETERS.validate_json(res.content)
        assert payload["unavailable_hosts"] == []
        listed = _ROWS.validate_python(payload["schedules"])
        # Each host reconciled the release's built-ins at start, every one disabled.
        builtins = sorted(
            (r["host"], r["name"], r["enabled"]) for r in listed if r["name"] in _BUILTINS
        )
        assert builtins == sorted(
            (host, name, False) for host in ("air", "mini") for name in _BUILTINS
        )
        rows = [r for r in listed if r["name"] not in _BUILTINS]
        assert [(r["host"], r["scope"], r["id"], r["name"], r["action"]) for r in rows] == [
            ("air", "machine", 1, "air-machine-job", "script"),
            ("mini", "machine", 1, "mini-machine-job", "script"),
        ]
        assert len({str(r["schedule_key"]) for r in rows}) == 2

        await _assert_stop_disambiguation(client, route)
        await _assert_run_now_and_logs(client, route)
        await _assert_delete_and_unknown_scope(client, route)

        await air_stack.aclose()
        degraded = await client.get(route)
        assert degraded.status_code == 200
        degraded_payload = _PARAMETERS.validate_json(degraded.content)
        assert degraded_payload["unavailable_hosts"] == ["air"]


async def test_the_cli_controls_the_schedule_of_an_agent(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    config = configure_node(home, unused_tcp_port_factory())
    browser_port = unused_tcp_port_factory()
    write_user_cli_home(home, browser_port)
    key = schedule_key("mini", "local_agent", 7, str(AGENT))

    async def schedules(verb: str) -> str:
        code, out, error = await user_cli(home, "schedules", verb, key)
        assert (code, error) == (0, ""), f"{verb}: {error}"
        return out

    async with (
        serve_fixture(
            home, "host.log", partial(start_host, home, config, browser_port=browser_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{browser_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
        ) as client,
    ):
        _ = await get_when(client, "/api/schedules", lambda reply: reply.status_code == 200)
        _seed_agent_schedule(home, schedule_id=7)

        assert "enabled:     False" in await schedules("stop")
        assert "enabled:     True" in await schedules("start")
        assert f"key:         {key}" in await schedules("run-now")
        _ = await get_when(
            client, f"/api/agents/{AGENT}/timeline", lambda reply: _MESSAGE in reply.text
        )
        assert await schedules("delete") == f"deleted {key}\n"
        code, _, error = await user_cli(home, "schedules", "get", key)
        assert code == 1 and "HTTP 404" in error


_CRASH_JOB = """
import os
import subprocess
import sys
import time
from pathlib import Path

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
pending = Path("tree.pending")
pending.write_text(f"{os.getpid()} {child.pid}")
pending.rename("tree.ready")
time.sleep(300)
"""


async def _schedule_tree(marker: Path) -> tuple[OwnedProcess, OwnedProcess]:
    async with asyncio.timeout(10):
        while not marker.is_file():
            await asyncio.sleep(0.02)
    leader, child = (int(pid) for pid in marker.read_text().split())
    assert os.getpgid(leader) == os.getpgid(child) == leader
    return OwnedProcess.capture(psutil.Process(leader)), OwnedProcess.capture(psutil.Process(child))


async def test_host_restart_purges_the_schedule_process_group(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    config = configure_node(home, unused_tcp_port_factory(), activate=False)
    browser_port = unused_tcp_port_factory()
    _seed_machine_schedule(
        home, "mini", name="orphan-tree", script=_CRASH_JOB, now=datetime.now(UTC)
    )
    start = partial(start_host, home, config, browser_port=browser_port)
    runs_url = "/api/schedules/runs?host=mini&scope=machine&id=1"
    runs_adapter = TypeAdapter(list[ScheduleRunView])
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{browser_port}",
        headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        trust_env=False,
    ) as client:
        tree: tuple[OwnedProcess, ...] = ()
        try:
            async with serve_fixture(home, "before-crash.log", start) as host:
                _ = await get_when(client, runs_url, lambda response: response.status_code == 200)
                started = await client.post(
                    "/api/schedules/run-now", json={"host": "mini", "scope": "machine", "id": 1}
                )
                assert started.status_code == 200, started.text
                tree = await _schedule_tree(home / "state/node-schedules/1/tree.ready")
                host.kill()
                _ = await asyncio.wait_for(host.wait(), 10)
                assert all(process.live() for process in tree)
            async with serve_fixture(home, "after-crash.log", start):
                recovered = await get_when(
                    client,
                    runs_url,
                    lambda response: (
                        response.status_code == 200
                        and any(
                            run.note == "host restarted"
                            for run in runs_adapter.validate_json(response.content)
                        )
                    ),
                )
                [run] = runs_adapter.validate_json(recovered.content)
                assert run.note == "host restarted"
                assert not any(process.live() for process in tree)
        finally:
            for process in tree:
                _ = process.send_signal(signal.SIGKILL)
