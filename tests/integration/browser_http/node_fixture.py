import asyncio
import hashlib
import json
import os
import random
import shlex
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from hashlib import blake2s
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO, cast
from uuid import UUID

import httpx
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.idempotency import USER_SEND_OPERATION_PREFIX
from base.host.env.port_lease import lease_ports
from meiva_meta_harness.agent_host.invocation.host_authority.authority_store import (
    AgentAuthorityStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    RouteConfig,
    load_registry_config,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_json import HOST_BOOTSTRAP_FIELDS
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
    agent_row,
    route_row,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import (
    REGISTRY_DOCUMENTS,
    RegistryRow,
    replace_documents,
    upsert_rows,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from meiva_meta_harness.domain.to_user.delivery.read_state import AdvanceSeen, apply_read_state
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import latest_publication_seq
from meiva_meta_harness.fleet.config import read_fleet_bootstrap
from meiva_meta_harness.host.host_bootstrap import meiva_token_file
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

HOST_TOKEN = "fixture-host-token-host-fixture-token"  # noqa: S105
_RECEIPT = TypeAdapter(dict[str, object])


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
    legacy_aliases: bool = False,
    birth: bool = False,
) -> Path:
    workspace = home / "workspace"
    provider_home = home / ".claude"
    for directory in (workspace, provider_home):
        directory.mkdir()
    token_file = meiva_token_file(home)
    _ = token_file.write_text(HOST_TOKEN, encoding="ascii")
    token_file.chmod(0o600)
    del birth
    config = home / "host-config.json"
    sdk_scope, sdk_agents = _sdk_config(home, sdk_peer_port)
    agents_raw: list[dict[str, object]] = [
        {
            "agent": str(AGENT),
            "host_node": "mini",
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
    if legacy_aliases:
        document["legacy_aliases"] = legacy_alias_entries(((42, AGENT), (43, OTHER_AGENT)))
    document["agents"] = agents_raw
    save_node_config(home, config, document, seed=True)
    return config


def save_node_config(
    home: Path, config_path: Path, document: Mapping[str, object], *, seed: bool = False
) -> None:
    """Write the closed host bootstrap and keep the test home's host.db registry in step."""
    bootstrap = {key: value for key, value in document.items() if key in HOST_BOOTSTRAP_FIELDS}
    registry_keys = {"agents", "routes", "legacy_aliases", "agent_numbering"}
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
    routes = [
        RouteConfig.model_validate_json(json.dumps(entry))
        for entry in _object_list(document.get("routes", []))
    ]
    documents = {
        name: json.dumps(document[name])
        for name in REGISTRY_DOCUMENTS
        if document.get(name) is not None
    }
    registry.seed(
        source_sha256=hashlib.sha256(raw).hexdigest(),
        agents=agents,
        routes=routes,
        documents=documents,
    )


def _sync_node_registry(registry: HostRegistry, document: Mapping[str, object]) -> None:
    with registry.write() as conn:
        rows: list[RegistryRow] = []
        if "agents" in document:
            _ = conn.execute("DELETE FROM host_agent_registry WHERE kind = 'configured'")
            for entry in _object_list(document["agents"]):
                rows.append(
                    agent_row(
                        AgentConfig.model_validate_json(json.dumps(entry)),
                        "configured",
                    )
                )
        if "routes" in document:
            _ = conn.execute("DELETE FROM host_agent_registry WHERE kind = 'route'")
            for entry in _object_list(document["routes"]):
                rows.append(route_row(RouteConfig.model_validate_json(json.dumps(entry))))
        if rows:
            _ = upsert_rows(conn, rows, recorded_at=registry.recorded_at())
        for name in REGISTRY_DOCUMENTS:
            if name in document:
                value = document[name]
                replace_documents(
                    conn,
                    {name: None if value is None else json.dumps(value)},
                    recorded_at=registry.recorded_at(),
                )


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


def legacy_alias_entries(entries: tuple[tuple[int, UUID], ...]) -> list[JsonValue]:
    result: list[JsonValue] = []
    for alias, agent in entries:
        result.append({"alias": alias, "agent": str(agent)})
    return result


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
        "host_node": "mini",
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
    browser_origin: str | None = None,
) -> asyncio.subprocess.Process:
    browser = (
        ()
        if browser_port is None
        else (
            "--browser-port",
            str(browser_port),
            *(("--browser-origin", browser_origin) if browser_origin else ()),
        )
    )
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "meiva_meta_harness.deploy_tools.composition.host_runtime",
        "--home",
        str(home),
        "--config",
        str(config),
        *browser,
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


def seed_publications(home: Path) -> Path:
    directory = home / "state" / "agents" / str(AGENT)
    directory.mkdir(parents=True)
    database = directory / "agent.db"
    authority = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    created = datetime(2026, 9, 1, tzinfo=UTC)
    # (id, source_key, mode, content, runtime_source_key)
    publications: list[tuple[int, str, str, str | None, bytes | None]] = [
        (12000, "inline", "naive", "A published answer", None),
        (9007199254740993, "ref", "prefix", None, b"A" * 32),
    ]
    AGENT_DB.ensure(database, darwin=False, timeout_s=3)
    with AGENT_DB.write(database, darwin=False, timeout_s=3) as conn:
        authority.initialize(conn)
        for publication_id, source_key, mode, content, _ref in publications:
            _ = conn.execute(
                "INSERT INTO timeline_items "
                "(seq, rev, item_id, kind, status, user_facing, show_timestamp, payload, "
                "body_state, created_at, source_key, meta_json) "
                "VALUES (?, ?, ?, 'assistant_message', 'completed', 1, 1, ?, ?, ?, ?, ?)",
                (
                    publication_id,
                    publication_id,
                    f"pub:{source_key}",
                    content if content is not None else "",
                    "available" if content is not None else "unavailable",
                    created.isoformat(),
                    source_key,
                    f'{{"reply_mode":"{mode}"}}',
                ),
            )
            _ = conn.execute(
                "INSERT INTO timeline_meta (singleton, rev) VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET rev = MAX(timeline_meta.rev, excluded.rev)",
                (publication_id,),
            )
        apply_read_state(conn, AdvanceSeen(12000), latest_delivery_seq=latest_publication_seq)
    return database


async def user_cli(home: Path, *args: str) -> tuple[int, str, str]:
    """Run `meiva agents` against the gateway named in `home/user.json`."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "meiva_meta_harness.cli",
        "agents",
        "--node-config",
        str(home / "user.json"),
        *args,
        env={
            "HOME": str(home),
            "PATH": os.defpath,
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "MEIVA_HOME": str(home / "absent-legacy-home"),
            "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert not (home / "absent-legacy-home").exists()
    assert process.returncode is not None
    return process.returncode, stdout.decode(), stderr.decode()
