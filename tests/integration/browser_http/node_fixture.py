import asyncio
import hashlib
import json
import os
import random
import shlex
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from hashlib import blake2s
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO, cast
from uuid import UUID

import httpx
from pydantic import TypeAdapter

from base.api_contracts.idempotency import USER_SEND_OPERATION_PREFIX
from base.host.env.tests.port_lease import lease_ports
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    load_registry_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_json import HOST_BOOTSTRAP_FIELDS
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    agent_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import (
    RegistryRow,
    registry_database,
    upsert_rows,
)
from meiva_meta_harness.deploy_tools.composition.tests.watched_host import (
    assert_opened_off_the_loop,
    watched_host,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.fleet.config import read_fleet_bootstrap
from meiva_meta_harness.host.host_bootstrap import host_config_path, meiva_token_file

HOST_TOKEN = "fixture-host-token-host-fixture-token"  # noqa: S105
_RECEIPT = TypeAdapter(dict[str, object])
_LIST_FRAME: TypeAdapter[dict[str, object]] = TypeAdapter(dict[str, object])
_LIST_ROWS: TypeAdapter[list[dict[str, object]]] = TypeAdapter(list[dict[str, object]])
_NAMES: TypeAdapter[list[str]] = TypeAdapter(list[str])


def lease_fixture_ports(count: int) -> list[int]:
    return lease_ports(count, rng=random.SystemRandom())


def user_key(label: str) -> str:
    identifier = UUID(bytes=blake2s(label.encode(), digest_size=16).digest(), version=4)
    return f"{USER_SEND_OPERATION_PREFIX}{identifier}"


def _claude_executable(home: Path) -> Path:
    fixture = home / "claude_fixture.py"
    source = files("meiva_meta_harness.agent_host.invocation.provider.tests").joinpath(
        "host_claude_cli.py"
    )
    _ = fixture.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    executable = home / "claude"
    _ = executable.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fixture))} "$@"\n',
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return executable


def configure_node(
    home: Path,
    port: int,
    *,
    activate: bool = True,
    sdk_peer_port: int | None = None,
    numbered: bool = False,
) -> Path:
    workspace = home / "workspace"
    provider_home = home / ".claude"
    for directory in (workspace, provider_home):
        directory.mkdir()
    token_file = meiva_token_file(home)
    _ = token_file.write_text(HOST_TOKEN, encoding="ascii")
    token_file.chmod(0o600)
    config = home / "host-config.json"
    sdk_scope, sdk_agents = _sdk_config(home, sdk_peer_port)
    agents_raw: list[dict[str, object]] = [
        {
            "agent": str(AGENT),
            "workspace": str(workspace),
            "activate": activate,
        },
        *sdk_agents,
    ]
    document: dict[str, object] = {
        "node": "mini",
        "cluster": CLUSTER,
        "claude": str(_claude_executable(home)),
        "port": port,
        "poll_s": 0.05,
        **sdk_scope,
    }
    document["agents"] = agents_raw
    save_node_config(home, config, document, seed=True)
    if numbered:
        learn_aliases(home, {AGENT: 42, OTHER_AGENT: 43})
    return config


def learn_aliases(home: Path, aliases: Mapping[UUID, int]) -> None:
    """Settle `aliases` in this home's alias table, as claims would have."""
    store = FleetAliasStore(
        registry_database(home.resolve()), "mini", darwin=False, timeout_s=5, clock=time.time
    )
    _ = store.record(aliases)


def save_node_config(
    home: Path, config_path: Path, document: Mapping[str, object], *, seed: bool = False
) -> None:
    """Write the closed host bootstrap and keep the test home's host.db registry in step."""
    bootstrap = {key: value for key, value in document.items() if key in HOST_BOOTSTRAP_FIELDS}
    registry_keys = {"agents", "routes"}
    unknown = set(document) - set(HOST_BOOTSTRAP_FIELDS) - registry_keys
    if unknown:
        raise ValueError(f"unknown host.json fixture keys: {sorted(unknown)}")
    _ = config_path.write_text(json.dumps(bootstrap), encoding="utf-8")
    registry = HostRegistry(
        home.resolve(), darwin=False, now=lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )
    if seed:
        _seed_node_registry(registry, config_path.read_bytes(), document)
    else:
        _sync_node_registry(registry, document)


def _seed_node_registry(registry: HostRegistry, raw: bytes, document: Mapping[str, object]) -> None:
    agents = [
        AgentConfig.model_validate_json(json.dumps(entry))
        for entry in _object_list(document.get("agents", []))
    ]
    registry.seed(source_sha256=hashlib.sha256(raw).hexdigest(), agents=agents)


def _sync_node_registry(registry: HostRegistry, document: Mapping[str, object]) -> None:
    with registry.write() as conn:
        rows: list[RegistryRow] = []
        if "agents" in document:
            _ = conn.execute("DELETE FROM host_agent_registry")
            for entry in _object_list(document["agents"]):
                rows.append(agent_row(AgentConfig.model_validate_json(json.dumps(entry))))
        if rows:
            _ = upsert_rows(conn, rows)


def read_node_document(home: Path, config_path: Path) -> dict[str, object]:
    """The bootstrap plus registry fields as one mutable fixture document."""
    home = home.resolve()
    bootstrap = read_fleet_bootstrap(config_path, home=home)
    config = load_registry_config(bootstrap.local(), home=home)
    return {
        **config.model_dump(mode="json", exclude_unset=True),
        **bootstrap.model_dump(mode="json", include={"peer"}, exclude_unset=True),
    }


def _object_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise TypeError(f"expected a list, got {type(value).__name__}")
    return cast(list[object], value)


def write_cluster_token(home: Path) -> Path:
    path = meiva_token_file(home)
    _ = path.write_text(HOST_TOKEN, encoding="ascii")
    path.chmod(0o600)
    return path


def _sdk_config(home: Path, port: int | None) -> tuple[dict[str, object], list[dict[str, object]]]:
    if port is None:
        return {}, []
    workspace = home / "sdk-target"
    workspace.mkdir()
    _ = (home / "workspace" / "sdk-fixture.txt").write_text("registered workspace")
    peer: dict[str, object] = {
        "host": "127.0.0.1",
        "port": port,
        "endpoints": {},
    }
    target: dict[str, object] = {
        "agent": str(OTHER_AGENT),
        "workspace": str(workspace),
        "activate": True,
    }
    return {"enable_sdk": True, "peer": peer}, [target]


async def start_host(
    home: Path,
    config: Path,
    env: dict[str, str],
    log: BinaryIO,
    *,
    browser_port: int | None = None,
    public: tuple[int, str] | None = None,
    options: tuple[str, ...] = (),
) -> asyncio.subprocess.Process:
    """`public` is the public entry's port and the origin configured for it; `options` are more
    arguments of the Host's command line."""
    browser = () if browser_port is None else ("--browser-port", str(browser_port))
    if public is not None:
        browser += ("--public-port", str(public[0]), "--browser-origin", public[1])
    return await asyncio.create_subprocess_exec(
        *watched_host(home),
        "--config",
        str(config),
        *browser,
        *options,
        env=env,
        stdout=log,
        stderr=asyncio.subprocess.STDOUT,
    )


@asynccontextmanager
async def serve_fixture(
    home: Path,
    log_name: str,
    start: Callable[[dict[str, str], BinaryIO], Awaitable[asyncio.subprocess.Process]],
) -> AsyncGenerator[asyncio.subprocess.Process]:
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "MEIVA_HOME": str(home),
        "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
    }
    log_path = home / log_name
    with log_path.open("ab") as log:
        process = await start(env, log)
        try:
            yield process
        except BaseException as exc:
            exc.add_note(log_path.read_text(encoding="utf-8", errors="replace")[-8000:])
            if (host_log := home / "logs" / "host.jsonl").is_file():
                exc.add_note(host_log.read_text(encoding="utf-8", errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()
    # An open on the event loop stops every request, stream and peer of the Host until it returns.
    assert_opened_off_the_loop(home)


async def get_when(
    client: httpx.AsyncClient,
    path: str,
    ready: Callable[[httpx.Response], bool],
    *,
    timeout_s: float = 30.0,
) -> httpx.Response:
    async with asyncio.timeout(timeout_s):
        while True:
            with suppress(httpx.ConnectError):
                response = await client.get(path)
                if ready(response):
                    return response
            await asyncio.sleep(0.05)


def write_user_cli_home(home: Path, gateway_port: int) -> None:
    """Give `user_cli` a host home whose token and browser port reach the gateway."""
    cli_home = home / "user-cli"
    cli_home.mkdir(exist_ok=True)
    token_file = meiva_token_file(cli_home)
    _ = token_file.write_bytes(meiva_token_file(home).read_bytes())
    token_file.chmod(0o600)
    deploy = {
        "python_bin": sys.executable,
        "uv_bin": "/usr/local/bin/uv",
        "host_label": "meiva.agent-host",
        "browser_port": gateway_port,
        "host": {"browser_session_db": str(cli_home / "sessions.sqlite3")},
    }
    _ = host_config_path(cli_home).write_text(json.dumps({"deploy": deploy}), encoding="utf-8")


async def user_cli(home: Path, *args: str) -> tuple[int, str, str]:
    """Run `meiva agents` from the host home `write_user_cli_home` wrote."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "meiva_meta_harness.cli",
        "agents",
        *args,
        env={
            "HOME": str(home),
            "PATH": os.defpath,
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "MEIVA_HOME": str(home / "absent-legacy-home"),
            "MEIVA_NODE_HOME": str(home / "user-cli"),
            "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert not (home / "absent-legacy-home").exists()
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()


LIVE_LIST = "/api/chat/live/agents/stream"


async def read_agent_list(
    client: httpx.AsyncClient, path: str = LIVE_LIST, *, hosts: int = 1
) -> httpx.Response:
    """The Agent list a page holds once `hosts` Hosts have said their part or been found silent,
    as one reply. A refused stream is returned as it is."""
    async with asyncio.timeout(20), client.stream("GET", path) as response:
        if response.status_code != 200:
            _ = await response.aread()
            return response
        rows: dict[str, object] = {}
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            frame = _LIST_FRAME.validate_json(line.removeprefix("data: "))
            if frame["type"] != "roster":
                continue
            if frame["reset"]:
                rows = {}
            for agent in _NAMES.validate_python(frame["removed"]):
                del rows[agent]
            for row in _LIST_ROWS.validate_python(frame["agents"]):
                rows[str(row["agent"])] = row
            silent = _NAMES.validate_python(frame["unavailable_hosts"])
            if len(_LIST_FRAME.validate_python(frame["hosts"])) + len(silent) >= hosts:
                return httpx.Response(
                    200,
                    json={"agents": list(rows.values()), "unavailable_hosts": silent},
                    headers={"Cache-Control": response.headers["Cache-Control"]},
                    request=response.request,
                )
    raise AssertionError("the Agent list stream ended early")


async def agent_list_when(
    client: httpx.AsyncClient,
    ready: Callable[[httpx.Response], bool],
    path: str = LIVE_LIST,
    *,
    hosts: int = 1,
    timeout_s: float = 30.0,
) -> httpx.Response:
    async with asyncio.timeout(timeout_s):
        while True:
            with suppress(httpx.ConnectError):
                response = await read_agent_list(client, path, hosts=hosts)
                if ready(response):
                    return response
            await asyncio.sleep(0.05)
