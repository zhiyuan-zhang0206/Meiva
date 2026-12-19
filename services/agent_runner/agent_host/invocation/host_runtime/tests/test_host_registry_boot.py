import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.history.live_timeline import LiveTimelinePage
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import AttachedRunStatus
from base.host.boundary.untyped import object_of
from base.paths import repo_root
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    NodeConfig,
    read_config,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry.host_registry import (
    agent_row,
)
from services.agent_runner.agent_host.invocation.host_runtime.registry_store import upsert_rows

from .birth_fixture import birth_writer, fixture_registry
from .registry_fixture import seeded_home

_TOKEN = "fixture-only-local-token-bbbbbbbbbbbbbbbb"  # noqa: S105
_HOST = "services.agent_runner.agent_host.invocation.host_runtime"
_ROSTER = TypeAdapter(dict[str, list[dict[str, JsonValue]]])
_MCP = TypeAdapter(dict[str, object])


def _write_bootstrap(path: Path, config: HostConfig) -> None:
    bootstrap = NodeConfig.model_validate(
        {key: value for key, value in config.model_dump().items() if key in NodeConfig.model_fields}
    )
    _ = path.write_text(bootstrap.model_dump_json(exclude_unset=True), encoding="utf-8")


def _upsert_agents(home: Path, entries: list[AgentConfig]) -> None:
    registry = fixture_registry(home)
    with registry.write() as conn:
        _ = upsert_rows(
            conn,
            [agent_row(entry, "configured") for entry in entries],
            recorded_at=registry.recorded_at(),
        )


@asynccontextmanager
async def _host(
    home: Path, config: Path, port: int, log: str, *, browser: int | None = None
) -> AsyncGenerator[httpx.AsyncClient]:
    origin = f"http://127.0.0.1:{port if browser is None else browser}"
    browser_args = (
        ()
        if browser is None
        else (
            "--browser-port",
            str(browser),
            "--browser-origin",
            origin,
        )
    )
    with (home / log).open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            _HOST,
            "--home",
            str(home),
            "--config",
            str(config),
            *browser_args,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
            env={
                "HOME": str(home),
                "PATH": os.defpath,
                "MEIVA_HOME": str(home),
                "MEIVA_CONFIG_FETCH": "skip",
            },
        )
        try:
            async with httpx.AsyncClient(
                base_url=origin,
                timeout=30,
                trust_env=False,
                headers={"Authorization": f"Bearer {_TOKEN}", "X-Meiva-Browser-Origin": origin},
            ) as client:
                for _ in range(2400):
                    assert process.returncode is None
                    try:
                        reply = await client.get("/healthz")
                    except httpx.RequestError:
                        await asyncio.sleep(0.05)
                        continue
                    assert reply.status_code == 200
                    break
                else:
                    pytest.fail("Agent Host listener is unavailable")
                yield client
        except BaseException as error:
            error.add_note((home / log).read_text(errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 60)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()
                    raise


async def _roster(client: httpx.AsyncClient) -> dict[str, JsonValue]:
    reply = await client.post("/host-local/roster", json={})
    assert reply.status_code == 200, reply.text
    rows = _ROSTER.validate_json(reply.content)["agents"]
    return {str(row["agent"]): row.get("alias") for row in rows}


async def test_seeded_home_boots_with_the_roster_and_aliases_from_host_db(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, legacy = seeded_home(tmp_path, agents=200, routes=200, active=20)
    _ = legacy.local_token_file.write_text(_TOKEN)
    legacy.local_token_file.chmod(0o600)
    config = legacy.model_copy(update={"port": unused_tcp_port})
    _write_bootstrap(request.config, config)
    home = request.home.resolve()
    bootstrap = request.config.read_bytes()
    assert len(bootstrap) < 2048
    assert read_config(request.config, home=home) == config

    async with _host(home, request.config, config.port, "host-seeded.log") as client:
        before = await _roster(client)
    assert len(before) == 21
    assert before[str(legacy.agents[20].agent)] == 1019
    async with _host(home, request.config, config.port, "host-seeded-again.log") as client:
        after = await _roster(client)
    assert after == before
    assert request.config.read_bytes() == bootstrap


@pytest.mark.parametrize(
    ("failure", "sdk", "diagnostic"),
    [
        ("binary", False, "an existing absolute executable file is required"),
        ("binary", True, "an existing absolute executable file is required"),
        ("workspace", False, "an existing absolute directory is required"),
        ("provider-home", False, "File exists"),
        ("provider-link", False, "Symlink loop"),
    ],
)
async def test_bad_external_agent_stays_offline_while_host_serves(
    tmp_path: Path, unused_tcp_port: int, failure: str, sdk: bool, diagnostic: str
) -> None:
    request, legacy = seeded_home(tmp_path, agents=1, routes=0, active=1)
    home = request.home.resolve()
    healthy, broken = legacy.agents
    executable = home / "missing-codex" if failure == "binary" else legacy.claude
    workspace = home / "missing-workspace" if failure == "workspace" else broken.workspace
    broken = broken.model_copy(update={"harness": Harness.CODEX, "workspace": workspace})
    if failure == "provider-home":
        (home / ".codex").rmdir()
        _ = (home / ".codex").write_text("a file cannot be a provider home")
    if failure == "provider-link":
        (home / ".codex").rmdir()
        (home / ".codex").symlink_to(".codex")
    config = legacy.model_copy(
        update={
            "agents": [healthy, broken],
            "codex": executable,
            "port": unused_tcp_port,
            "enable_sdk": sdk,
            "workspace_root": request.workspace_root,
        }
    )
    _ = config.local_token_file.write_text(_TOKEN)
    config.local_token_file.chmod(0o600)
    _write_bootstrap(request.config, config)
    _upsert_agents(home, [healthy, broken])

    async with _host(home, request.config, config.port, "host-with-broken-agent.log") as client:
        assert set(await _roster(client)) == {str(healthy.agent)}
        log = (home / "logs" / "host.jsonl").read_text()
        assert f"Agent {broken.agent} stays inactive" in log and diagnostic in log


_CASCADE = "app-cascade"
_BINDING = "a" * 32
_PAIRING = "fixture-only-pairing"
_TICKET = "fixture-ticket"


async def _agent_status(client: httpx.AsyncClient, agent: UUID) -> str:
    reply = await client.post(
        "/mcp",
        headers={"X-Meiva-Client-Pairing": _PAIRING},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_status",
                "arguments": {"agent": str(agent)},
            },
        },
    )
    assert reply.status_code == 200, reply.text
    result = _MCP.validate_python(_MCP.validate_json(reply.content)["result"])
    assert result["isError"] is False, reply.text
    structured = _MCP.validate_python(result["structuredContent"])
    assert isinstance(structured["status"], str)
    return structured["status"]


async def _timeline_run_status(client: httpx.AsyncClient, agent: UUID) -> AttachedRunStatus:
    reply = await client.get(
        f"/api/agents/{agent}/timeline",
        params={"order": "desc", "before_prior_id": "latest"},
    )
    assert reply.status_code == 200, reply.text
    status = LiveTimelinePage.model_validate_json(reply.content).attached_run_status
    assert status is not None
    return status


class _AgyStatus:
    def __init__(self) -> None:
        self.status = "CASCADE_RUN_STATUS_IDLE"
        self.broken = False
        self.malformed = False
        self.reads: list[str] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status = 500
        wire = b"{}"
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").splitlines()
            _method, path, _ = head[0].split()
            fields = dict(line.lower().split(": ", 1) for line in head[1:] if line)
            body = await reader.readexactly(int(fields.get("content-length", "0")))
            if fields.get("x-codeium-csrf-token") != _TICKET:
                status = 403
            elif path.endswith("/GetWorkspaceInfos"):
                status, wire = 200, b"{}"
            elif path.endswith("/GetCascadeTrajectory"):
                payload = _MCP.validate_json(body)
                self.reads.append(str(payload["cascadeId"]))
                if not self.broken:
                    status = 200
                    wire = (
                        b'{"status":"CASCADE_RUN_STATUS_RUNNING","numTotalSteps":1}'
                        if self.malformed
                        else json.dumps(
                            {
                                "status": self.status,
                                "numTotalSteps": 0,
                                "trajectory": {"steps": []},
                            }
                        ).encode()
                    )
            else:
                status = 404
        except (asyncio.IncompleteReadError, OSError, ValueError):
            status, wire = 400, b"{}"
        writer.write(
            f"HTTP/1.1 {status} Test\r\nContent-Length: {len(wire)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + wire
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()


@asynccontextmanager
async def _agy_server() -> AsyncGenerator[tuple[_AgyStatus, int]]:
    app = _AgyStatus()
    listener = await asyncio.start_server(app.handle, "127.0.0.1", 0)
    async with listener:
        address = object_of(listener.sockets[0].getsockname)
        _, port = TypeAdapter(tuple[str, int]).validate_python(address)
        yield app, port


def _register_agy_hub(home: Path, port: int) -> None:
    hub = home / ".gemini" / "antigravity" / "daemon" / "hub_fixture.json"
    hub.parent.mkdir(parents=True, exist_ok=True)
    _ = hub.write_text(json.dumps({"httpPort": port, "csrfToken": _TICKET}))


async def _assert_on_demand_run_status(client: httpx.AsyncClient, agent: UUID, home: Path) -> None:
    assert await _timeline_run_status(client, agent) == "unavailable"
    assert await _agent_status(client, agent) == "unavailable"
    async with _agy_server() as (app, port):
        _register_agy_hub(home, port)
        app.status = "CASCADE_RUN_STATUS_RUNNING"
        assert await _timeline_run_status(client, agent) == "running"
        assert app.reads == [_CASCADE]
        assert await _agent_status(client, agent) == "running"
        assert app.reads == [_CASCADE, _CASCADE]
        app.status = "CASCADE_RUN_STATUS_IDLE"
        assert await _timeline_run_status(client, agent) == "idle"
        assert await _agent_status(client, agent) == "idling"
        app.broken = True
        assert await _timeline_run_status(client, agent) == "unavailable"
        assert await _agent_status(client, agent) == "unavailable"
        app.broken = False
        app.malformed = True
        assert await _timeline_run_status(client, agent) == "unavailable"
        assert await _agent_status(client, agent) == "unavailable"
        reads = len(app.reads)
        await asyncio.sleep(0.3)
        assert len(app.reads) == reads


async def test_attached_home_reads_run_status_on_demand(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    request, legacy = seeded_home(tmp_path.resolve(), agents=0, routes=0)
    home = request.home
    (original,) = legacy.agents
    attached = original.model_copy(update={"harness": Harness.ANTIGRAVITY})
    host_port, browser_port = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = legacy.model_copy(
        update={"agents": [attached], "port": host_port, "antigravity": Path("/usr/bin/false")}
    )
    _write_bootstrap(request.config, config)
    _upsert_agents(home, [attached])
    _ = config.local_token_file.write_text(_TOKEN)
    config.local_token_file.chmod(0o600)

    writes = birth_writer(request, config)
    (writes.node.agent_state_dir / str(attached.agent)).mkdir()
    writes.activate(attached.agent)
    record = home / _CASCADE / ".system_generated" / "logs" / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    record.touch()
    ddl = (
        (repo_root() / "db" / "schema.sql")
        .read_text()
        .split("-- Host-level webhook subscriptions")[0]
    )
    with writes.local_turn_transaction(attached.agent, write=True) as (conn, _):
        for statement in ddl.split(";"):
            if statement.strip():
                _ = conn.execute(statement)
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1,?,?,?,?)",
            (_BINDING, sha256(_PAIRING.encode()).digest(), _CASCADE, str(record)),
        )

    async with _host(home, request.config, host_port, "host.log", browser=browser_port) as client:
        await _assert_on_demand_run_status(client, attached.agent, home)
    assert not record.read_bytes()
