import asyncio
import json
import os
import sqlite3
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import TimelinePageV4
from base.api_contracts.external_bridge.wire import (
    BRIDGE_EVENTS,
    BridgeBinding,
    BridgeEvent,
    BridgeEvents,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    NodeConfig,
    read_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import host_db_connection
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_contracts import (
    BridgeClaim,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.bridge_identity import (
    BridgeIdentityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_5 import (
    downgrade_to_version_5,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.version_4 import (
    downgrade_to_version_4,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import agent_row
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import upsert_rows
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    birth_writer,
    fixture_registry,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.registry_fixture import seeded_home
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file, meiva_token_file
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_TOKEN = "fixture-only-local-token-bbbbbbbbbbbbbbbb"  # noqa: S105
_HOST = "meiva_meta_harness.deploy_tools.composition.host_runtime"
_ROSTER = TypeAdapter(dict[str, list[dict[str, JsonValue]]])
_MCP = TypeAdapter(dict[str, object])


def _write_bootstrap(path: Path, config: HostConfig) -> None:
    bootstrap = config.model_dump_json(include=set(NodeConfig.model_fields))
    _ = path.write_text(bootstrap, encoding="utf-8")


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
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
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


async def test_a_host_updated_from_the_previous_release_keeps_every_number_and_parent(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, seeded = seeded_home(tmp_path, agents=2, routes=1, active=2)
    parent, child, other = (entry.agent for entry in seeded.agents)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    config = seeded.model_copy(update={"port": unused_tcp_port})
    _write_bootstrap(request.config, config)
    home = request.home.resolve()
    host_db = home / "state" / "host.db"
    downgrade_to_version_4(host_db)
    facts = {"spawner": "agent:42", "display_to_user": False, "label": "Old label"}
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.execute(
            "UPDATE host_agent_registry "
            "SET entry_json = json_set(entry_json, '$.directory_facts', json(?)) "
            "WHERE agent_uuid = ?",
            (json.dumps(facts), str(child)),
        )

    async with _host(home, request.config, config.port, "host-updated.log") as client:
        roster = await _roster(client)
    assert roster == {str(parent): 42, str(child): 1000, str(other): 1001}
    entries = {entry.agent: entry for entry in read_config(request.config, home=home).agents}
    migrated = entries[child]
    assert (migrated.parent, migrated.display_to_user, migrated.label) == (
        parent,
        False,
        "Old label",
    )
    async with _host(home, request.config, config.port, "host-updated-again.log") as client:
        assert await _roster(client) == roster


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
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    _write_bootstrap(request.config, config)
    _upsert_agents(home, [healthy, broken])

    async with _host(home, request.config, config.port, "host-with-broken-agent.log") as client:
        assert set(await _roster(client)) == {str(healthy.agent)}
        log = (home / "logs" / "host.jsonl").read_text()
        assert f"Agent {broken.agent} stays inactive" in log and diagnostic in log


async def _agent_status(client: httpx.AsyncClient, agent: UUID) -> str:
    reply = await client.post(
        "/mcp",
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
        params={"limit": "1"},
    )
    assert reply.status_code == 200, reply.text
    status = TimelinePageV4.model_validate_json(reply.content).run_status
    assert status is not None
    return status


def _stage_bridge(writes: HostLocalWrites, agent: UUID) -> BridgeBinding:
    with writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    store = BridgeIdentityStore(
        writes.node.host_db, False, lambda: "fixture", writes.node.commit_gate
    )
    with host_db_connection(writes.node.host_db) as conn:
        store.bind(
            conn,
            agent,
            BridgeClaim(
                provider="antigravity",
                native_session_id="00000000-0000-4000-a000-00000000f027",
                label="Bridge Worker",
            ),
        )
    binding = store.active_binding(agent)
    assert binding is not None
    return binding


async def _push_status(
    client: httpx.AsyncClient,
    binding: BridgeBinding,
    token: str,
    status: AttachedRunStatus,
    seq: int,
) -> None:
    body = BridgeEvents(
        agent_uuid=binding.agent_uuid,
        binding_id=binding.binding_id,
        generation=binding.generation,
        provider=binding.provider,
        native_session_id=binding.native_session_id,
        events=[
            BridgeEvent(
                binding_id=binding.binding_id,
                generation=binding.generation,
                event_id=f"status-{seq}",
                seq=seq,
                payload=BridgeStatus(status=status),
            )
        ],
    )
    reply = await client.post(
        BRIDGE_EVENTS,
        json=body.model_dump(mode="json"),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert reply.status_code == 200, reply.text


async def test_attached_home_serves_bridge_status_projection(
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
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)

    writes = birth_writer(request, config)
    (writes.node.agent_state_dir / str(attached.agent)).mkdir()
    writes.activate(attached.agent)
    binding = _stage_bridge(writes, attached.agent)
    async with _host(home, request.config, host_port, "host.log", browser=browser_port) as client:
        token = local_mcp_token_file(home).read_text().strip()
        assert await _agent_status(client, attached.agent) == "unavailable"
        statuses: tuple[tuple[AttachedRunStatus, str], ...] = (
            ("running", "running"),
            ("idle", "idling"),
            ("unavailable", "unavailable"),
        )
        for seq, (status, agent_status) in enumerate(statuses, start=1):
            await _push_status(client, binding, token, status, seq)
            assert await _timeline_run_status(client, attached.agent) == status
            assert await _agent_status(client, attached.agent) == agent_status


def _schema_version(database: Path) -> object:
    with closing(sqlite3.connect(database)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()


async def test_a_host_updated_from_version_5_agent_databases_boots_and_records_turns(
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
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)

    writes = birth_writer(request, config)
    database = writes.node.agent_state_dir / str(attached.agent) / "agent.db"
    database.parent.mkdir()
    writes.activate(attached.agent)
    binding = _stage_bridge(writes, attached.agent)
    downgrade_to_version_5(database)
    assert _schema_version(database) == (5,)

    async with _host(home, request.config, host_port, "host.log", browser=browser_port) as client:
        assert _schema_version(database) == (AGENT_DB.version,)
        token = local_mcp_token_file(home).read_text().strip()
        await _push_status(client, binding, token, "running", 1)
        assert await _agent_status(client, attached.agent) == "running"
        await _push_status(client, binding, token, "idle", 2)
        assert await _timeline_run_status(client, attached.agent) == "idle"
