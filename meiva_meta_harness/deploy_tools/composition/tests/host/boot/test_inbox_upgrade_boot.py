"""A real Agent Host process takes over the message databases of the previous release."""

import asyncio
import json
import shlex
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.idempotency import USER_SEND_OPERATION_PREFIX
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_5 import (
    downgrade_to_version_5,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_6 import (
    downgrade_host_to_version_6,
    downgrade_to_version_6,
    queue_unsent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_8 import (
    downgrade_host_to_version_8,
    downgrade_host_to_version_10,
    downgrade_to_version_8,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.tests.agent_version_12 import (
    downgrade_to_version_12,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import birth_writer
from meiva_meta_harness.deploy_tools.composition.tests.host.boot_fixture import (
    TOKEN,
    booted_host,
    write_bootstrap,
)
from meiva_meta_harness.deploy_tools.composition.tests.host.registry_fixture import (
    bulk_agent,
    seeded_home,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.host.host_bootstrap import meiva_token_file
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

_READ = "message read before the upgrade"
_UNREAD_USER = "unread human message"
_UNREAD_PEER = "unread peer message"
_UNREAD_SHELL = "unread shell completion"
_UNSENT_PEER = "unsent agent message"
_UNSENT_SCHEDULE = "unsent node schedule message"


def _user_key(index: int) -> str:
    return f"{USER_SEND_OPERATION_PREFIX}0190a000-0000-4000-8000-{index:012d}"


def _claude(home: Path) -> Path:
    source = files("meiva_meta_harness.agent_host.invocation.provider.tests").joinpath(
        "host_claude_cli.py"
    )
    script = home / "claude_fixture.py"
    _ = script.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    executable = home / "claude"
    _ = executable.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n'
    )
    executable.chmod(0o700)
    return executable


def _prompts(home: Path) -> str:
    """Everything the fixture provider was given as input, across sessions."""
    inputs: list[str] = []
    for record in (home / ".claude").glob("projects/*/*.jsonl"):
        for line in record.read_text().splitlines():
            row = object_of(json.loads, line)
            assert is_object_dict(row)
            if row.get("type") == "user":
                inputs.append(json.dumps(row["message"]))
    return "\n".join(inputs)


async def _until(ready: Callable[[], bool]) -> None:
    async with asyncio.timeout(60):
        while not ready():
            await asyncio.sleep(0.05)


_SINGLE_COLUMN_ROWS = TypeAdapter(list[tuple[object]])
_SCHEMA_ROWS = TypeAdapter(list[tuple[str, str]])


def _column(database: Path, query: str) -> list[object]:
    with closing(sqlite3.connect(database)) as conn:
        rows = _SINGLE_COLUMN_ROWS.validate_python(object_of(conn.execute(query).fetchall))
        return [value for (value,) in rows]


def _schema(database: Path) -> dict[str, str]:
    with closing(sqlite3.connect(database)) as conn:
        raw = object_of(
            conn.execute("SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL").fetchall
        )
        rows = _SCHEMA_ROWS.validate_python(raw)
        return {name: " ".join(sql.replace('"', "").split()) for name, sql in rows}


def _assert_fresh_schemas(fresh: Path, agent_db: Path, host_db: Path) -> None:
    fresh.mkdir()
    AGENT_DB.ensure(fresh / "agent.db", darwin=False, timeout_s=5)
    HOST_DB.ensure(fresh / "host.db", darwin=False, timeout_s=5)
    assert _schema(agent_db) == _schema(fresh / "agent.db")
    assert _schema(host_db) == _schema(fresh / "host.db")


@pytest.mark.parametrize("downgrade", [downgrade_to_version_5, downgrade_to_version_6])
async def test_a_host_updated_from_an_earlier_release_keeps_every_inbox_message_once(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    downgrade: Callable[[Path], None],
) -> None:
    request, seeded = seeded_home(tmp_path.resolve(), agents=1, active=1)
    home = request.home.resolve()
    sender, receiver = seeded.agents[0].agent, bulk_agent(0)
    port, browser = unused_tcp_port_factory(), unused_tcp_port_factory()
    # Message delivery exists on a host that manages births, as a production host does.
    config = seeded.model_copy(
        update={
            "port": port,
            "claude": _claude(home),
            "enable_sdk": True,
            "workspace_root": request.workspace_root,
        }
    )
    write_bootstrap(request.config, config)
    _ = meiva_token_file(home).write_text(TOKEN)
    meiva_token_file(home).chmod(0o600)
    state = home / "state"

    def database(agent: UUID) -> Path:
        return state / "agents" / str(agent) / "agent.db"

    def boot(log: str):
        return booted_host(home, request.config, port, log, browser=browser)

    async def send(client: httpx.AsyncClient, key: str, content: str) -> httpx.Response:
        body = {"operation_key": key, "content": content}
        return await client.post(f"/api/agents/{sender}/inbox", json=body)

    async with boot("host-before.log") as client:
        reply = await send(client, _user_key(1), _READ)
        assert reply.status_code == 200, reply.text
        await _until(lambda: _column(database(sender), _PROJECTED) != [])

    # What the previous release still held when it stopped.
    writes = birth_writer(request)
    for principal, key, kind, content in (
        (f"user:{writes.node.cluster_id}", _user_key(2), InboxKind.USER, _UNREAD_USER),
        (f"agent:{receiver}", "peer-unread", InboxKind.PEER, _UNREAD_PEER),
        ("system", "shell-bg-complete:7", InboxKind.BACKGROUND_TASK, _UNREAD_SHELL),
    ):
        _ = writes.accept(
            InboundRequest(sender, OriginPrincipal(principal), OperationKey(key), kind, content)
        )
    for agent in (sender, receiver):
        downgrade(database(agent))
    downgrade_host_to_version_6(state / "host.db")
    queue_unsent(database(sender), str(receiver), "sdk-unsent", _UNSENT_PEER)
    queue_unsent(state / "host.db", str(receiver), "schedule:node:8:fire", _UNSENT_SCHEDULE)

    async with boot("host-updated.log") as client:
        await _until(
            lambda: all(
                text in _prompts(home) for text in (_UNREAD_USER, _UNREAD_PEER, _UNREAD_SHELL)
            )
        )
        replay = await send(client, _user_key(2), _UNREAD_USER)
        assert replay.json()["inserted"] is False, replay.text
    async with boot("host-updated-again.log") as client:
        reply = await send(client, _user_key(3), "after the second boot")
        assert reply.status_code == 200, reply.text
        await _until(lambda: "after the second boot" in _prompts(home))

    prompts = _prompts(home)
    for text in (_READ, _UNREAD_USER, _UNREAD_PEER, _UNREAD_SHELL):
        assert prompts.count(text) == 1, text
    assert _column(database(sender), "SELECT kind FROM host_inbox ORDER BY id") == [
        "user",
        "user",
        "peer",
        "background_task",
        "user",
    ]
    # What the outboxes still held is not sent; the log names each message that was dropped.
    assert _column(database(receiver), "SELECT kind FROM host_inbox") == []
    assert _UNSENT_PEER not in prompts and _UNSENT_SCHEDULE not in prompts
    log = (home / "logs" / "host.jsonl").read_text()
    for key in ("sdk-unsent", "schedule:node:8:fire"):
        assert f"Dropping an unsent message to agent {receiver} (operation_key {key})" in log
    _assert_fresh_schemas(tmp_path / "fresh", database(sender), state / "host.db")


async def test_a_host_updated_from_the_bridge_event_log_release_boots_and_keeps_its_bindings(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    request, seeded = seeded_home(tmp_path.resolve(), agents=1, active=1)
    home = request.home.resolve()
    agent = seeded.agents[0].agent
    port, browser = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = seeded.model_copy(update={"port": port})
    write_bootstrap(request.config, config)
    _ = meiva_token_file(home).write_text(TOKEN)
    meiva_token_file(home).chmod(0o600)
    host_db = home / "state" / "host.db"
    agent_db = home / "state" / "agents" / str(agent) / "agent.db"

    def boot(log: str):
        return booted_host(home, request.config, port, log, browser=browser)

    async with boot("host-before.log"):
        pass
    with closing(sqlite3.connect(host_db)) as conn, conn:
        _ = conn.execute(_BINDING, (str(agent),))
    downgrade_to_version_8(agent_db)
    downgrade_host_to_version_8(host_db)
    with closing(sqlite3.connect(agent_db)) as conn, conn:
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")

    async with boot("host-updated.log") as client:
        reply = await client.get(f"/api/agents/{agent}/timeline")
        assert reply.status_code == 200, reply.text

    assert _column(host_db, "SELECT agent_uuid FROM bridge_bindings") == [str(agent)]
    assert _column(host_db, _BOUND_RUNNER) == ["bridge"]
    _assert_fresh_schemas(tmp_path / "fresh", agent_db, host_db)


async def test_a_host_updated_from_the_previous_release_boots_and_keeps_its_history(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    """`agent.db` 12 and `host.db` 10 are what the release before this one left on a host."""
    request, seeded = seeded_home(tmp_path.resolve(), agents=1, active=1)
    home = request.home.resolve()
    agent = seeded.agents[0].agent
    port, browser = unused_tcp_port_factory(), unused_tcp_port_factory()
    config = seeded.model_copy(update={"port": port, "claude": _claude(home)})
    write_bootstrap(request.config, config)
    _ = meiva_token_file(home).write_text(TOKEN)
    meiva_token_file(home).chmod(0o600)
    host_db = home / "state" / "host.db"
    agent_db = home / "state" / "agents" / str(agent) / "agent.db"

    def boot(log: str):
        return booted_host(home, request.config, port, log, browser=browser)

    async def send(client: httpx.AsyncClient, index: int, content: str) -> None:
        body = {"operation_key": _user_key(index), "content": content}
        reply = await client.post(f"/api/agents/{agent}/inbox", json=body)
        assert reply.status_code == 200, reply.text

    async with boot("host-before.log") as client:
        await send(client, 1, _READ)
        await _until(lambda: _column(agent_db, _PROJECTED) != [])
    downgrade_to_version_12(agent_db)
    downgrade_host_to_version_10(host_db)
    with closing(sqlite3.connect(agent_db)) as conn, conn:
        _ = conn.execute("INSERT INTO host_authority VALUES (1, 'c', ?)", (str(agent),))
    assert _column(agent_db, "PRAGMA user_version") == [12]
    assert _column(host_db, "PRAGMA user_version") == [10]
    kept = _column(agent_db, _ITEMS)
    assert kept

    async with boot("host-updated.log") as client:
        reply = await client.get(f"/api/agents/{agent}/timeline")
        assert reply.status_code == 200, reply.text
        assert _READ in reply.text
        await send(client, 2, "after the update")
        await _until(lambda: "after the update" in _prompts(home))

    assert _column(agent_db, _ITEMS)[: len(kept)] == kept
    assert set(_column(host_db, "SELECT runner FROM host_agent_registry")) == {"host"}
    _assert_fresh_schemas(tmp_path / "fresh", agent_db, host_db)


_ITEMS = "SELECT item_id FROM timeline_items ORDER BY seq"
_BINDING = (
    "INSERT INTO bridge_bindings VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', ?, 'codex', "
    "'0190a000-0000-7000-8000-000000000021', 'active')"
)
_BOUND_RUNNER = "SELECT runner FROM host_agent_registry JOIN bridge_bindings USING (agent_uuid)"
_PROJECTED = "SELECT inbox_id FROM host_projected_turn_inputs"
