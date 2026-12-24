"""A real Host process whose core serves while something beside the core cannot start."""

import asyncio
import json
import socket
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.api_contracts.host.health import HOST_NAME, HostHealth, SideServiceHealth
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import fixture_registry
from meiva_meta_harness.deploy_tools.composition.tests.host.boot_fixture import (
    TOKEN,
    booted_host,
    write_bootstrap,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.registry_fixture import (
    bulk_agent,
    seeded_home,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file, meiva_token_file
from meiva_meta_harness.host.net.peer_exchange import HOST_QUIESCE_PATH
from meiva_meta_harness.host_deploy.fs_ops import default_health_probe
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB
from meiva_meta_harness.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB
from meiva_meta_harness.storage.schemas.shells import SHELLS_DB


def _home(tmp_path: Path, port: int, *, agents: int = 0) -> tuple[Path, Path]:
    """A home and its bootstrap file, with `agents` active Agents."""
    request, seeded = seeded_home(tmp_path.resolve(), agents=agents, active=agents)
    _ = meiva_token_file(request.home).write_text(TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    write_bootstrap(request.config, seeded.model_copy(update={"port": port}))
    return request.home.resolve(), request.config


async def _health(client: httpx.AsyncClient) -> HostHealth:
    reply = await client.get("/healthz")
    assert reply.status_code == 200, reply.text
    return HostHealth.model_validate_json(reply.content)


async def _service(client: httpx.AsyncClient, name: str, state: str) -> SideServiceHealth:
    """The side service `name` once it is in `state`."""
    async with asyncio.timeout(30):
        while True:
            (found,) = [one for one in (await _health(client)).side_services if one.name == name]
            if found.state == state:
                return found
            await asyncio.sleep(0.05)


async def test_a_host_serves_without_its_attention_store_and_opens_it_once_it_can(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port)
    store = home / "turn-activity.sqlite3"
    _ = store.write_bytes(b"this is not a database" * 100)

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        found = await _service(client, "attention", "degraded")
        assert found.reason is not None and "not a database" in found.reason

        store.unlink()
        assert (await _service(client, "attention", "up")).reason is None


async def test_an_attention_store_that_goes_away_while_the_host_runs_is_noticed(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port)
    store = home / "turn-activity.sqlite3"
    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        _ = await _service(client, "attention", "up")
        said = default_health_probe(f"http://127.0.0.1:{unused_tcp_port}/healthz")
        assert said is not None and said.name == HOST_NAME and Path(said.home) == home.resolve()
        for path in home.glob("turn-activity.sqlite3*"):
            path.unlink()
        _ = store.write_bytes(b"this is not a database" * 100)
        _ = await _service(client, "attention", "degraded")
        store.unlink()
        _ = await _service(client, "attention", "up")


async def test_a_host_that_was_asked_to_end_its_turns_says_so(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port)
    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        assert not (await _health(client)).quiescing
        reply = await client.post(HOST_QUIESCE_PATH, json={})
        assert reply.status_code == 200, reply.text
        assert (await _health(client)).quiescing


async def test_a_host_serves_without_its_built_in_skills_and_copies_them_once_it_can(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port)
    skills = home / "skills"
    _ = skills.write_text("a file where the skills belong")
    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        found = await _service(client, "skills", "degraded")
        assert found.reason is not None and str(skills) in found.reason
        skills.unlink()
        _ = await _service(client, "skills", "up")
    assert (skills / "meiva-guide" / "SKILL.md").is_file()


async def test_a_host_serves_while_no_agent_can_be_born_and_no_session_can_join(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port)
    root = tmp_path / "new-agents"
    _ = root.write_text("a file where the workspaces belong")
    bootstrap = TypeAdapter(dict[str, object]).validate_json(config.read_text())
    births = {"enable_sdk": True, "claude": "/usr/bin/false", "workspace_root": str(root)}
    _ = config.write_text(json.dumps({**bootstrap, **births}), encoding="utf-8")
    token = local_mcp_token_file(home)
    _ = token.write_text("invalid")
    token.chmod(0o600)

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        no_births = await _service(client, "new Agents", "degraded")
        assert no_births.reason is not None and "File exists" in no_births.reason
        no_sessions = await _service(client, "local sessions", "degraded")
        assert no_sessions.reason is not None and token.name in no_sessions.reason

        root.unlink()
        token.unlink()
        _ = await _service(client, "new Agents", "up")
        _ = await _service(client, "local sessions", "up")
    assert root.is_dir() and token.is_file()


async def test_a_host_serves_when_none_of_its_agents_databases_opens(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port, agents=1)
    fixture_registry(home).remove(AGENT)
    broken = bulk_agent(0)
    before = _database_without_a_step(home, broken).read_bytes()

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        health = await _health(client)
        assert health.no_agent_database_opens
        assert [one.agent for one in health.unstarted_agents] == [broken]
    assert _agent_db(home, broken).read_bytes() == before


async def test_a_host_serves_while_its_built_in_schedules_cannot_be_reconciled(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port)
    host_db = home / "state" / "host.db"
    with HOST_DB.write(host_db, darwin=False, timeout_s=5) as conn:
        _ = conn.execute(
            "CREATE TRIGGER refuse_schedules BEFORE INSERT ON schedules "
            "BEGIN SELECT RAISE(ABORT, 'no schedule fits'); END"
        )

    async with booted_host(home, config, unused_tcp_port, "host.log", env={"TZ": "UTC"}) as client:
        found = await _service(client, "built-in schedules", "degraded")
        assert found.reason is not None and "no schedule fits" in found.reason
        # Every other schedule fires.
        _ = await _service(client, "schedules", "up")

        with closing(sqlite3.connect(host_db, timeout=5)) as conn:
            _ = conn.execute("DROP TRIGGER refuse_schedules")
        _ = await _service(client, "built-in schedules", "up")


async def test_a_host_serves_while_its_browser_port_is_taken_and_listens_once_it_is_free(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    port, browser = unused_tcp_port_factory(), unused_tcp_port_factory()
    home, config = _home(tmp_path, port)
    with socket.socket() as other:
        other.bind(("127.0.0.1", browser))
        other.listen()
        async with booted_host(
            home, config, port, "host.log", options=("--browser-port", str(browser))
        ) as client:
            found = await _service(client, "browser", "degraded")
            assert found.reason is not None and f"127.0.0.1:{browser}" in found.reason

            other.close()
            _ = await _service(client, "browser", "up")
            answer = await client.get(f"http://127.0.0.1:{browser}/healthz")
            assert answer.status_code == 200


async def test_a_host_serves_while_its_port_for_other_hosts_is_taken(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    port, peers = unused_tcp_port_factory(), unused_tcp_port_factory()
    home, config = _home(tmp_path, port)
    bootstrap = TypeAdapter(dict[str, object]).validate_json(config.read_text())
    _ = config.write_text(
        json.dumps({**bootstrap, "peer": {"port": peers, "endpoints": {}}}), encoding="utf-8"
    )
    with socket.socket() as other:
        other.bind(("127.0.0.1", peers))
        other.listen()
        async with booted_host(home, config, port, "host.log") as client:
            _ = await _service(client, "other Hosts", "degraded")
            other.close()
            _ = await _service(client, "other Hosts", "up")
            assert (await client.get(f"http://127.0.0.1:{peers}/healthz")).status_code == 200


async def test_a_background_command_that_ends_while_the_shell_store_is_closed_is_still_reported(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port, agents=1)
    agent, store = bulk_agent(0), home / "state" / "shells.sqlite3"
    log = tmp_path / "build.log"
    _ = log.write_text("compiled\n[exit 3]\n")
    SHELLS_DB.ensure(store, darwin=False, timeout_s=5)
    now = datetime.now(UTC)
    with SHELLS_DB.write(store, darwin=False, timeout_s=5) as conn:
        _ = conn.execute(
            "INSERT INTO agent_shells (agent_uuid, session_id, pty_name, label, cwd, created_at, "
            "expires_at, is_background, notify_policy, log_path, completion_token) "
            "VALUES (?, 0, 'gone', 'build', ?, ?, ?, 1, 'always', ?, 'token')",
            (
                str(agent),
                str(tmp_path),
                now.isoformat(),
                (now + timedelta(hours=1)).isoformat(),
                str(log),
            ),
        )
    _set_version(store, 99)

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        found = await _service(client, "shells", "degraded")
        assert found.reason is not None and "SQLite schema version 99" in found.reason
        assert _shell_notices(home, agent) == []

        _set_version(store, SHELLS_DB.version)
        _ = await _service(client, "shells", "up")
        async with asyncio.timeout(30):
            while not (notices := _shell_notices(home, agent)):
                await asyncio.sleep(0.05)
    (notice,) = notices
    assert "'build' finished with exit code 3" in notice


def _agent_db(home: Path, agent: UUID) -> Path:
    return home / "state" / "agents" / str(agent) / "agent.db"


def _database_without_a_step(home: Path, agent: UUID) -> Path:
    """An `agent.db` of a version this release cannot upgrade."""
    database = _agent_db(home, agent)
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as conn:
        _ = conn.executescript("CREATE TABLE legacy (id INTEGER); PRAGMA user_version = 3;")
    return database


def _set_version(database: Path, version: int) -> None:
    with closing(sqlite3.connect(database, timeout=5)) as conn:
        _ = conn.execute(f"PRAGMA user_version = {version}")


def _shell_notices(home: Path, agent: UUID) -> list[str]:
    with AGENT_DB.read(_agent_db(home, agent), timeout_s=5) as conn:
        rows = conn.execute(
            "SELECT content FROM host_inbox WHERE operation_key LIKE 'shell-bg-complete:%'"
        ).fetchall()
    return [content for (content,) in TypeAdapter(list[tuple[str]]).validate_python(rows)]


async def _open_chat(client: httpx.AsyncClient, agent: UUID) -> httpx.Response:
    """What the user gets who opens the Agent's chat."""
    return await client.post(
        "/host-local/user-scoped",
        json={"action": "timeline", "agent": str(agent), "values": {"agent": str(agent)}},
    )


async def test_one_agent_whose_saved_settings_cannot_be_read_stays_out_alone(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port, agents=2)
    broken, fine = bulk_agent(0), bulk_agent(1)
    database = home / "state" / "runtime-overrides.sqlite3"
    RUNTIME_OVERRIDES_DB.ensure(database, darwin=False, timeout_s=5)
    with RUNTIME_OVERRIDES_DB.write(database, darwin=False, timeout_s=5) as conn:
        _ = conn.execute(
            "INSERT INTO host_runtime_overrides (agent, pin, switched) VALUES (?, 'no pin', 1)",
            (str(broken),),
        )

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        (unstarted,) = (await _health(client)).unstarted_agents
        assert unstarted.agent == broken
        assert "its saved settings cannot be read" in unstarted.reason
        roster = await client.post("/host-local/roster", json={})
        assert str(fine) in roster.text and str(broken) not in roster.text


async def test_one_agent_whose_database_has_no_step_to_this_release_stays_out_alone(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    home, config = _home(tmp_path, unused_tcp_port, agents=2)
    broken, fine = bulk_agent(0), bulk_agent(1)
    database = _database_without_a_step(home, broken)
    before = database.read_bytes()

    async with booted_host(home, config, unused_tcp_port, "host.log") as client:
        health = await _health(client)
        (unstarted,) = [one for one in health.unstarted_agents if one.agent == broken]
        assert "SQLite schema version 3" in unstarted.reason

        roster = await client.post("/host-local/roster", json={})
        assert roster.status_code == 200, roster.text
        assert str(fine) in roster.text and str(broken) not in roster.text

        answer = await _open_chat(client, broken)
        assert answer.status_code == 503
        assert "has not started it" in answer.text and "SQLite schema version 3" in answer.text
    assert database.read_bytes() == before
    assert [path.name for path in database.parent.iterdir()] == ["agent.db"]
