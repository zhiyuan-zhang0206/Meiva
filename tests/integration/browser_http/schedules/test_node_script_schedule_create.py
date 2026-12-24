"""An operator registers a script as a schedule of this machine, from its command line only."""

from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import (
    HOST_SCHEDULES_CREATE_PATH,
    HOST_SCHEDULES_PEER_PATH,
)
from meiva_meta_harness.browser_http.contracts import routes as entry
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostSchedulesSnapshot,
    ScheduleRunView,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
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

_RUNS = TypeAdapter(list[ScheduleRunView])
_REPLY: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_LOW_DISK = "Free disk space is below the limit"
_NAME = "disk-check"
# What the CLI would send; every other entrance is offered the same.
_CREATE: dict[str, JsonValue] = {
    "name": _NAME,
    "script": "print('ran')",
    "trigger_kind": "every",
    "interval_seconds": 60,
}


def _disk_check(limit_bytes: int) -> str:
    return f"""
import shutil

import meiva

free = shutil.disk_usage(".").free
if free < {limit_bytes}:
    meiva.agents.send_message("{AGENT}", "{_LOW_DISK}")
print("checked")
"""


@dataclass(frozen=True)
class _Host:
    home: Path
    config: Path
    client: httpx.AsyncClient
    browser: str
    control: str
    peer: str

    async def cli(self, *args: str) -> tuple[int, str, str]:
        return await user_cli(self.home, "schedules", *args)

    async def create(self, script: Path, *options: str) -> tuple[int, str, str]:
        return await self.cli("create", str(script), *options, "--host-config", str(self.config))

    async def named(self, name: str) -> list[str]:
        reply = await self.client.get(f"{self.browser}{entry.SCHEDULES}")
        rows = HostSchedulesSnapshot.model_validate_json(reply.content).schedules
        return [row.schedule_key for row in rows if row.name == name]

    async def run_to_its_end(self, key: str) -> None:
        code, _, error = await self.cli("run-now", key)
        assert code == 0, error
        host, scope, _, schedule_id = key.rsplit(":", 3)
        runs = await get_when(
            self.client,
            f"{self.browser}{entry.SCHEDULES_RUNS}?host={host}&scope={scope}&id={schedule_id}",
            lambda reply: any(run.ok is not None for run in _RUNS.validate_json(reply.content)),
        )
        assert [(run.ok, run.note) for run in _RUNS.validate_json(runs.content)] == [(True, None)]

    def received(self) -> list[tuple[str, str]]:
        database = self.home / "state" / "agents" / str(AGENT) / "agent.db"
        with AGENT_DB.read(database, timeout_s=5) as conn:
            facts = read_inbound_facts(conn, AGENT, after_id=0, limit=10)
        return [(fact.receipt.principal.value, fact.content) for fact in facts]


@asynccontextmanager
async def _running_host(home: Path, port: Callable[[], int]) -> AsyncGenerator[_Host]:
    control, browser, peer, absent = (port() for _ in range(4))
    config = configure_node(home, control)
    document = read_node_document(home, config)
    document["peer"] = {
        "host": "127.0.0.1",
        "port": peer,
        "endpoints": {"air": f"http://127.0.0.1:{absent}"},
    }
    save_node_config(home, config, document)
    write_user_cli_home(home, browser)
    async with (
        serve_fixture(home, "host.log", partial(start_host, home, config, browser_port=browser)),
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {HOST_TOKEN}"}, trust_env=False, timeout=30
        ) as client,
    ):
        host = _Host(
            home,
            config,
            client,
            *(f"http://127.0.0.1:{number}" for number in (browser, control, peer)),
        )
        for url in (f"{host.browser}{entry.SCHEDULES}", f"{host.peer}/healthz"):
            _ = await get_when(client, url, lambda reply: reply.status_code == 200)
        yield host


async def test_a_disk_check_registered_from_the_cli_messages_an_agent_as_the_machine(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    script = home / "disk_check.py"
    async with _running_host(home, unused_tcp_port_factory) as host:
        # Enough space: the check runs and says nothing.
        _ = script.write_text(_disk_check(0), encoding="utf-8")
        code, out, error = await host.create(script, "--name", "enough", "--every", "60")
        assert (code, error) == (0, "")
        assert "action:      script" in out and "enabled:     True" in out
        assert "every 60s" in out
        [enough] = await host.named("enough")
        assert f"key:         {enough}" in out
        await host.run_to_its_end(enough)
        assert host.received() == []

        # No disk has this much space.
        _ = script.write_text(_disk_check(1 << 80), encoding="utf-8")
        code, _, error = await host.create(script, "--name", _NAME, "--every", "60")
        assert (code, error) == (0, "")
        [low] = await host.named(_NAME)
        await host.run_to_its_end(low)
        assert host.received() == [("machine-schedule:mini", _LOW_DISK)]


async def test_a_refused_trigger_creates_nothing_and_says_why(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    script = home / "job.py"
    _ = script.write_text("print('PRIVATE_SCRIPT')", encoding="utf-8")
    async with _running_host(home, unused_tcp_port_factory) as host:
        for options, reason in (
            (("--every", "5"), "interval_seconds: Input should be greater than or equal to 30"),
            (("--cron", "not a cron"), "cron"),
            (("--every", "60", "--timezone", "Nowhere/Land"), "Nowhere/Land"),
            (("--at", "2099-01-01T03:00:00"), "run_at"),
        ):
            code, out, error = await host.create(script, "--name", _NAME, *options)
            assert (code, out) == (1, ""), options
            assert reason in error and "PRIVATE_SCRIPT" not in error, error
        code, _, error = await host.create(home / "absent.py", "--name", _NAME, "--every", "60")
        assert code == 1 and "absent.py" in error
        assert await host.named(_NAME) == []

        for options, trigger in (
            (("--at", "2099-01-01T03:00:00+00:00"), "at 2099-01-01T03:00:00+00:00"),
            (
                ("--cron", "0 3 * * *", "--timezone", "Asia/Shanghai"),
                "cron 0 3 * * * (Asia/Shanghai)",
            ),
        ):
            code, out, error = await host.create(script, "--name", "good", *options)
            assert (code, error) == (0, "") and trigger in out, out


async def _offer_to_the_browser_listener(host: _Host) -> None:
    """The page, the web server in front of it and a public name all arrive at this listener."""
    page = {"Origin": host.browser, "X-Meiva-Browser-Origin": host.browser}
    web_server = {"X-Forwarded-Host": host.browser.removeprefix("http://")}
    for headers in ({}, page, web_server, {"Host": "web.example.test"}):
        for path in (
            entry.SCHEDULES,
            f"{entry.SCHEDULES}/create",
            HOST_SCHEDULES_CREATE_PATH,
        ):
            reply = await host.client.post(f"{host.browser}{path}", json=_CREATE, headers=headers)
            assert reply.status_code in {403, 404, 405}, (path, headers, reply.text)


async def _offer_to_mcp(host: _Host) -> None:
    local = local_mcp_token_file(host.home).read_text().strip()
    arguments = {**_CREATE, "message": "Tick", "target_agent": str(AGENT)}
    call: JsonValue = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "create_schedule", "arguments": arguments},
    }
    for path, token in ((entry.MCP, HOST_TOKEN), (entry.MCP_LOCAL, local)):
        reply = await host.client.post(
            f"{host.browser}{path}", json=call, headers={"Authorization": f"Bearer {token}"}
        )
        body = _REPLY.validate_json(reply.content)
        result = body.get("result")
        assert "error" in body or (isinstance(result, dict) and result["isError"] is True), body


async def _offer_as_a_peer(host: _Host) -> None:
    direct = await host.client.post(f"{host.peer}{HOST_SCHEDULES_CREATE_PATH}", json=_CREATE)
    assert direct.status_code == 404
    for action in ("create", "schedule_create"):
        relayed = await host.client.post(
            f"{host.peer}{HOST_SCHEDULES_PEER_PATH}",
            json={"sender_host": "air", "action": action, **_CREATE},
        )
        assert relayed.status_code == 400, relayed.text


async def test_only_the_command_line_of_this_machine_can_create_a_script(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _running_host(tmp_path.resolve(), unused_tcp_port_factory) as host:
        await _offer_to_the_browser_listener(host)
        await _offer_to_mcp(host)
        await _offer_as_a_peer(host)
        create = f"{host.control}{HOST_SCHEDULES_CREATE_PATH}"
        for authorization in ("", "Bearer wrong-token-0123456789abcdef0123456789"):
            refused = await host.client.post(
                create, json=_CREATE, headers={"Authorization": authorization}
            )
            assert refused.status_code == 401
        # A request cannot name another host to create it on.
        elsewhere = await host.client.post(create, json={**_CREATE, "host": "air"})
        assert elsewhere.status_code == 400
        assert await host.named(_NAME) == []

        # The same request is good at the one entrance that takes it.
        made = await host.client.post(create, json=_CREATE)
        assert made.status_code == 200, made.text
        assert len(await host.named(_NAME)) == 1
